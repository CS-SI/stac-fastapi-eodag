# -*- coding: utf-8 -*-
# Copyright 2025, CS GROUP - France, https://www.cs-soprasteria.com
#
# This file is part of stac-fastapi-eodag project
#     https://www.github.com/CS-SI/stac-fastapi-eodag
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Data-download extension."""

import glob
import logging
import os
import re
from io import BufferedReader
from shutil import make_archive, rmtree
from typing import Annotated, Any, Iterator, cast
from urllib.parse import unquote

import attr
from eodag.api.core import EODataAccessGateway
from eodag.api.product._product import EOProduct
from eodag.api.product.metadata_mapping import ONLINE_STATUS, STAGING_STATUS, get_metadata_path_value
from eodag.utils.exceptions import EodagError
from fastapi import APIRouter, FastAPI, Path, Request
from fastapi.responses import JSONResponse, RedirectResponse, StreamingResponse
from stac_fastapi.api.errors import NotFoundError
from stac_fastapi.api.routes import create_async_endpoint
from stac_fastapi.types.extension import ApiExtension
from stac_fastapi.types.search import APIRequest

from stac_fastapi.eodag.config import get_settings
from stac_fastapi.eodag.errors import (
    DownloadError,
    MisconfiguredError,
    NoMatchingCollection,
    NotAvailableError,
    ValidationError,
)

logger = logging.getLogger(__name__)


class BaseDataDownloadClient:
    """Defines a pattern for implementing the data download extension."""

    def _try_presign_asset(self, product: EOProduct, asset_name: str | None, auth: Any) -> RedirectResponse | None:
        """Return a presigned URL redirect when available."""
        if product.downloader_auth and asset_name and asset_name not in ["downloadLink", "zarr"]:
            if asset_name not in product.assets:
                raise NotAvailableError(f"Asset {asset_name} is not available.")
            asset_values = product.assets[asset_name]
            # return presigned url if available
            try:
                presigned_url = product.downloader_auth.presign_url(asset_values)
                return RedirectResponse(presigned_url, status_code=302)
            except NotImplementedError:
                logger.info("Presigned urls not supported for %s with auth %s", product.downloader, auth)
            except EodagError:
                logger.info("Presigned url could not be fetched for %s", asset_name)
        return None

    def _prepare_zarr_file_asset(self, product: EOProduct, asset_name: str | None, file_path: str, item_id: str) -> str:
        """Add the requested file URL to the product assets."""
        if not asset_name or not asset_name.endswith("zarr") or asset_name not in product.assets:
            raise NotFoundError(f"{asset_name} is not a Zarr asset of item {item_id}")

        new_asset_name = file_path.lstrip("/")
        path_to_validate = new_asset_name
        while True:
            if any(part in ("", ".", "..") for part in path_to_validate.split("/")):
                raise ValidationError("Invalid file path")
            decoded_path = unquote(path_to_validate)
            if decoded_path == path_to_validate:
                break
            path_to_validate = decoded_path

        base_url = product.assets[asset_name]["href"]
        target_url = f"{base_url.rstrip('/')}/{new_asset_name}"
        product.assets.update({new_asset_name: {"href": target_url}})
        return new_asset_name

    def _get_zarr_file_response(
        self,
        product: EOProduct,
        downloader: Any,
        asset_name: str | None,
        file_path: str,
        item_id: str,
        auth: Any,
    ) -> StreamingResponse | RedirectResponse:
        """Return a presigned or streamed response for a file in a Zarr asset."""
        new_asset_name = self._prepare_zarr_file_asset(product, asset_name, file_path, item_id)
        presigned_response = self._try_presign_asset(product, new_asset_name, auth)
        if presigned_response:
            return presigned_response

        try:
            s = downloader.stream_download(
                product,
                auth=auth,
                asset=re.escape(new_asset_name),
                wait=-1,
                timeout=-1,
            )
        except NotImplementedError as exc:
            raise MisconfiguredError("Zarr file streaming is not supported by this provider") from exc

        headers = s.headers.copy()
        headers.pop(
            "Accept-Ranges", None
        )  # Remove Accept-Ranges header because range requests are currently not supported
        return StreamingResponse(s.content, headers=headers, media_type=(s.media_type or "application/octet-stream"))

    def _file_to_stream(
        self,
        file_path: str,
    ) -> StreamingResponse:
        """Break a file into chunck and return it as a byte stream"""
        if os.path.isdir(file_path):
            # do not zip if dir contains only one file
            all_filenames = [
                f for f in glob.glob(os.path.join(file_path, "**", "*"), recursive=True) if os.path.isfile(f)
            ]
            if len(all_filenames) == 1:
                filepath_to_stream = all_filenames[0]
            else:
                filepath_to_stream = f"{file_path}.zip"
                logger.debug(
                    "Building archive for downloaded product path %s",
                    filepath_to_stream,
                )
                make_archive(file_path, "zip", file_path)
                rmtree(file_path)
        else:
            filepath_to_stream = file_path

        filename = os.path.basename(filepath_to_stream)
        return StreamingResponse(
            content=self._read_file_chunks_and_delete(open(filepath_to_stream, "rb")),
            headers={
                "content-disposition": f"attachment; filename={filename}",
            },
        )

    def _read_file_chunks_and_delete(self, opened_file: BufferedReader, chunk_size: int = 64 * 1024) -> Iterator[bytes]:
        """Yield file chunks and delete file when finished."""
        while True:
            data = opened_file.read(chunk_size)
            if not data:
                opened_file.close()
                os.remove(opened_file.name)
                logger.debug("%s deleted after streaming complete", opened_file.name)
                break
            yield data
        yield data

    def get_data_with_file(
        self,
        federation_backend: str,
        collection_id: str,
        item_id: str,
        asset_name: str | None,
        request: Request,
        file_path: str,
    ) -> StreamingResponse | RedirectResponse | JSONResponse:
        """Download data with file path (wrapper for get_data)."""
        return self.get_data(federation_backend, collection_id, item_id, asset_name, request, file_path)

    def get_data(
        self,
        federation_backend: str,
        collection_id: str,
        item_id: str,
        asset_name: str | None,
        request: Request,
        file_path: str | None = None,
    ) -> StreamingResponse | RedirectResponse | JSONResponse:
        """Download an asset"""

        dag = cast(EODataAccessGateway, request.app.state.dag)

        # check if the collection is known
        try:
            dag.get_collection_from_alias(collection_id)
        except NoMatchingCollection as e:
            raise NotFoundError(e) from e

        search_results = dag.search(id=item_id, collection=collection_id, provider=federation_backend)
        if len(search_results) > 0:
            product = cast(EOProduct, search_results[0])

        else:
            raise NotFoundError(
                f"Could not find {item_id} item in {collection_id} collection",
                f" for backend {federation_backend}.",
            )

        settings = get_settings()
        auto_order_whitelist = settings.auto_order_whitelist
        if federation_backend in auto_order_whitelist:
            logger.info(f"Provider {federation_backend} is whitelisted, ordering product before download")
            auth = product.downloader_auth.authenticate() if product.downloader_auth else None
            logger.debug(f"Polling product {product}")
            try:
                order_method_name = "order"
                order_method = getattr(product.downloader, order_method_name)
                order_method(product=product, auth=auth)
            # when a NotAvailableError is catched, it means the product is not ready and still needs to be polled
            except NotAvailableError:
                product.properties["order:status"] = STAGING_STATUS
            except Exception as e:
                if (
                    isinstance(e, DownloadError) or isinstance(e, ValidationError)
                ) and "order status could not be checked" in e.args[0]:
                    raise NotFoundError(f"Item {item_id} does not exist. Please order it first") from e
                raise NotFoundError(e) from e

        try:
            auth = product.downloader_auth.authenticate() if product.downloader_auth else None
        except Exception as e:
            logger.error(f"Authentication failed: {e}")
            raise NotAvailableError("Token not ready, authentication failed. Please try again later.") from e

        if product.downloader is None:
            logger.error("No downloader available for %s", product)
            raise NotFoundError(
                f"Impossible to download {item_id} item in {collection_id} collection",
                f" for backend {federation_backend}.",
            )
        if product.properties.get("order:status", ONLINE_STATUS) != ONLINE_STATUS:
            # "title" property is a fake one create by EODAG, set it to the item ID
            # (the same one as order ID) to make error message clearer
            product.properties["title"] = product.properties["id"]
            # "orderLink" property is set to auth provider conf matching url to create its auth plugin
            status_link_metadata = product.downloader.config.order_on_response["metadata_mapping"]["eodag:status_link"]
            product.properties["eodag:order_link"] = product.properties["eodag:status_link"] = get_metadata_path_value(
                cast(str | list[str | None], status_link_metadata)
            ).format(orderId=item_id)

            search_link_metadata = product.downloader.config.order_on_response["metadata_mapping"].get(
                "eodag:search_link"
            )
            if search_link_metadata:
                product.properties["eodag:search_link"] = get_metadata_path_value(
                    cast(str | list[str | None], search_link_metadata)
                ).format(orderId=item_id)

            order_status_method = getattr(product.downloader, "_order_status", None)
            if not order_status_method:
                raise MisconfiguredError("Product downloader must have the order status request method")

            auth = product.downloader_auth.authenticate() if product.downloader_auth else None

            logger.debug("Poll product")
            try:
                order_status_method(product=product, auth=auth)
            # when a NotAvailableError is catched, it means the product is not ready and still needs to be polled
            except NotAvailableError:
                product.properties["order:status"] = STAGING_STATUS
            except Exception as e:
                if (
                    isinstance(e, DownloadError) or isinstance(e, ValidationError)
                ) and "order status could not be checked" in e.args[0]:
                    raise NotFoundError(f"Item {item_id} does not exist. Please order it first") from e
                raise NotFoundError(e) from e

        if file_path:
            return self._get_zarr_file_response(
                product,
                product.downloader,
                asset_name,
                file_path,
                item_id,
                auth,
            )

        presigned_response = self._try_presign_asset(product, asset_name, auth)
        if presigned_response:
            return presigned_response

        try:
            s = product.downloader.stream_download(
                product,
                auth=auth,
                asset=asset_name if asset_name != "downloadLink" else None,
                wait=-1,
                timeout=-1,
            )
            headers = s.headers.copy()
            headers.pop(
                "Accept-Ranges", None
            )  # Remove Accept-Ranges header because range requests are currently not supported
            download_stream = StreamingResponse(s.content, headers=headers, media_type=s.media_type)
        except NotImplementedError:
            logger.warning(
                "Download streaming not supported for %s: downloading locally then delete",
                product.downloader,
            )
            download_stream = self._file_to_stream(dag.download(product, extract=False, asset=asset_name))

        return download_stream


@attr.s
class DataDownloadUri(APIRequest):
    """Download data."""

    federation_backend: Annotated[str, Path(description="Federation backend name")] = attr.ib()
    collection_id: Annotated[str, Path(description="Collection ID")] = attr.ib()
    item_id: Annotated[str, Path(description="Item ID")] = attr.ib()
    asset_name: Annotated[str, Path(description="Item ID")] = attr.ib()


@attr.s
class DataDownloadUriWithFile(APIRequest):
    """Download data with file path."""

    federation_backend: Annotated[str, Path(description="Federation backend name")] = attr.ib()
    collection_id: Annotated[str, Path(description="Collection ID")] = attr.ib()
    item_id: Annotated[str, Path(description="Item ID")] = attr.ib()
    asset_name: Annotated[str, Path(description="Asset name")] = attr.ib()
    file_path: Annotated[str, Path(description="File path within zarr store")] = attr.ib()


@attr.s
class DataDownload(ApiExtension):
    """Data-download Extension.

    The download-data extension allow to download data directly through the EODAG STAC
    server.

    Usage:
    ------

        ``GET /data/{federation_backend}/{collection_id}/{item_id}/{asset_id}``
    """

    client: BaseDataDownloadClient = attr.ib(factory=BaseDataDownloadClient)
    router: APIRouter = attr.ib(factory=APIRouter)

    def register(self, app: FastAPI) -> None:
        """
        Register the extension with a FastAPI application.

        :param app: Target FastAPI application.
        :returns: None
        """
        self.router.prefix = app.state.router_prefix
        # Route for /data/{backend}/{collection}/{item}/{asset_name}
        self.router.add_api_route(
            name="Download data",
            path="/data/{federation_backend}/{collection_id}/{item_id}/{asset_name}",
            methods=["GET"],
            responses={
                200: {
                    "content": {
                        "application/octet-stream": {},
                    },
                }
            },
            endpoint=create_async_endpoint(self.client.get_data, DataDownloadUri),
        )

        # Route for /data/{backend}/{collection}/{item}/{asset_name}/{file_path}
        self.router.add_api_route(
            name="Download data with file path",
            path="/data/{federation_backend}/{collection_id}/{item_id}/{asset_name}/{file_path:path}",
            methods=["GET"],
            responses={
                200: {
                    "content": {
                        "application/octet-stream": {},
                    },
                }
            },
            endpoint=create_async_endpoint(self.client.get_data_with_file, DataDownloadUriWithFile),
        )
        app.include_router(self.router, tags=["Data download"])

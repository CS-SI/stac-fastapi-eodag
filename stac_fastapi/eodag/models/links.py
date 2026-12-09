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
"""link helpers."""

from typing import Any
from urllib.parse import ParseResult, parse_qs, quote, unquote, urlencode, urljoin, urlparse

import attr
import orjson
from stac_fastapi.types.requests import get_base_url
from stac_pydantic.links import Relations
from stac_pydantic.shared import MimeTypes
from starlette.requests import Request

from eodag.utils import update_nested_dict
from stac_fastapi.eodag.config import get_settings

# These can be inferred from the item/collection so they aren't included in the database
# Instead they are dynamically generated when querying the database using the classes defined below
INFERRED_LINK_RELS = ["self", "item", "collection", "root"]


def filter_links(links: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Remove inferred links."""
    return [link for link in links if link["rel"] not in INFERRED_LINK_RELS]


def merge_params(url: str, newparams: dict[str, list[str]]) -> str:
    """Merge url parameters."""
    u = urlparse(url)
    params = parse_qs(u.query)
    params.update(newparams)
    param_string = unquote(urlencode(params, True))

    href = ParseResult(
        scheme=u.scheme,
        netloc=u.netloc,
        path=u.path,
        params=u.params,
        query=param_string,
        fragment=u.fragment,
    ).geturl()
    return href


@attr.s
class BaseLinks:
    """Create inferred links common to collections and items."""

    request: Request = attr.ib()

    @property
    def base_url(self):
        """Get the base url."""
        return get_base_url(self.request)

    @property
    def url(self):
        """Get the current request url."""
        return str(self.request.url)

    def resolve(self, url: Any):
        """Resolve url to the current request url."""
        return urljoin(str(self.base_url), str(url))

    def link_self(self) -> dict[str, str]:
        """Return the self link."""
        return {"rel": Relations.self.value, "type": MimeTypes.json.value, "href": self.url, "title": "Current Page"}

    def link_root(self) -> dict[str, str]:
        """Return the root link."""
        return {
            "rel": Relations.root.value,
            "type": MimeTypes.json.value,
            "href": self.base_url,
            "title": get_settings().stac_fastapi_title,
        }

    def create_links(self, extensions: list[str]) -> list[dict[str, Any]]:
        """Return all inferred links."""
        links: list[dict[str, Any]] = []
        for name in dir(self):
            if name.startswith("link_") and callable(getattr(self, name)):
                link = getattr(self, name)()
                if link is not None:
                    links.append(link)
            elif name.startswith("links_") and callable(getattr(self, name)):
                new_links = getattr(self, name)()
                if new_links is not None:
                    links.extend(new_links)
            elif "extension_link" in name and callable(getattr(self, name)):
                extension_snake = name.split("_link")[0]
                extension_name = "".join(word.capitalize() for word in extension_snake.split("_"))
                if extension_name in extensions:
                    link = getattr(self, name)()
                    if link is not None:
                        links.append(link)
        return links

    def get_links(
        self,
        extensions: list[str],
        extra_links: list[dict[str, Any]] | None = None,
        request_json: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """
        Generate all the links.

        Get the links object for a stac resource by iterating through
        available methods on this class that start with link_.
        """
        if self.request.method == "POST":
            self.request.state.postbody = request_json
        # join passed in links with generated links
        # and update relative paths
        links = self.create_links(extensions)

        if extra_links:
            # For extra links passed in,
            # add links modified with a resolved href.
            # Drop any links that are dynamically
            # determined by the server (e.g. self, item, etc.)
            # Resolving the href allows for relative paths
            # to be stored in pgstac and for the hrefs in the
            # links of response STAC objects to be resolved
            # to the request url.
            links += [
                {**link, "href": self.resolve(link["href"])}
                for link in extra_links
                if link["rel"] not in INFERRED_LINK_RELS
            ]

        return links


@attr.s
class PagingLinks(BaseLinks):
    """Create links for paging."""

    next: str | None = attr.ib(kw_only=True, default=None)
    federation_backend: str | None = attr.ib(kw_only=True, default=None)

    def link_next(self) -> dict[str, Any] | None:
        """Create link for next page."""
        if self.next is None:
            return None

        method = self.request.method
        federation_filter = (
            {"query": {"federation:backends": {"eq": self.federation_backend}}} if self.federation_backend else {}
        )

        link = {
            "rel": Relations.next.value,
            "type": MimeTypes.geojson.value,
            "method": method,
            "title": "Next page",
        }

        if method == "GET":
            params = {"token": [str(self.next)]}
            existing_query = {}
            if "query" in self.request.query_params:
                existing_query = orjson.loads(self.request.query_params["query"])
            combined_query = {**existing_query, **federation_filter.get("query", {})}
            query_json = orjson.dumps(combined_query).decode()
            params["query"] = [quote(query_json)]
            link["href"] = merge_params(self.url, params)

        if method == "POST":
            post_body = update_nested_dict(
                self.request.state.postbody,
                {"token": self.next, **federation_filter},
            )
            link["href"] = str(self.request.url)
            link["body"] = post_body

        return link


@attr.s
class CollectionSearchPagingLinks(BaseLinks):
    """Create links for paging in collection search results."""

    next: dict[str, Any] | None = attr.ib(kw_only=True, default=None)
    prev: dict[str, Any] | None = attr.ib(kw_only=True, default=None)
    first: dict[str, Any] | None = attr.ib(kw_only=True, default=None)

    def link_next(self) -> dict[str, Any] | None:
        """Create link for next page."""
        if self.next is not None:
            href = merge_params(self.url, self.next["body"])

            # if next link is equal to this link, skip it
            if href == self.url:
                return None

            return {
                "rel": Relations.next.value,
                "type": MimeTypes.geojson.value,
                "href": href,
                "title": "Next page",
            }

        return None

    def link_prev(self) -> dict[str, Any] | None:
        """Create link for previous page."""
        if self.prev is not None:
            href = merge_params(self.url, self.prev["body"])

            # if prev link is equal to this link, skip it
            if href == self.url:
                return None

            return {
                "rel": Relations.previous.value,
                "type": MimeTypes.geojson.value,
                "href": href,
                "title": "Previous page",
            }

        return None

    def link_first(self) -> dict[str, Any] | None:
        """Create link for first page."""
        if self.first is not None:
            u = urlparse(self.url)
            params = parse_qs(u.query)

            offset_value = params.get("offset", ["0"])
            offset = int(offset_value[0])

            if offset == 0:
                return None

            href = merge_params(self.url, self.first["body"])

            return {
                "rel": "first",
                "type": MimeTypes.geojson.value,
                "href": href,
                "title": "First page",
            }

        return None


@attr.s
class CollectionLinksBase(BaseLinks):
    """Create inferred links specific to collections."""

    collection_id: str = attr.ib()
    collection_title: str = attr.ib()

    def collection_link(self, rel: str = Relations.collection.value) -> dict[str, str]:
        """Create a link to a collection."""
        return {
            "rel": rel,
            "type": MimeTypes.json.value,
            "href": self.resolve(f"collections/{self.collection_id}"),
            "title": f"{self.collection_title}",
        }


@attr.s
class CollectionLinks(CollectionLinksBase):
    """Create inferred links specific to collections."""

    def link_self(self) -> dict[str, str]:
        """Return the self link."""
        return self.collection_link(rel=Relations.self.value)

    def link_items(self) -> dict[str, str]:
        """Create the `item` link."""
        return {
            "rel": "items",
            "type": MimeTypes.geojson.value,
            "href": self.resolve(f"collections/{self.collection_id}/items"),
            "title": "Items",
        }

    def filter_extension_link_queryables(self) -> dict[str, str]:
        """Create the `queryables` link."""
        return {
            "rel": "http://www.opengis.net/def/rel/ogc/1.0/queryables",
            "type": MimeTypes.jsonschema.value,
            "href": self.resolve(f"collections/{self.collection_id}/queryables"),
            "title": "Queryables",
        }

    def collection_order_extension_link_retrieve(self) -> dict[str, Any]:
        """Create the `retrieve` links for the collection."""
        return {
            "rel": "retrieve",
            "type": MimeTypes.geojson.value,
            "href": self.resolve(f"collections/{self.collection_id}/order"),
            "method": "POST",
            "title": "Retrieve",
        }


@attr.s
class ItemCollectionLinks(CollectionLinksBase):
    """Create inferred links specific to collections."""

    def link_self(self) -> dict[str, str]:
        """Return the self link."""
        return {
            "rel": Relations.self.value,
            "type": MimeTypes.geojson.value,
            "href": self.resolve(f"collections/{self.collection_id}/items"),
            "title": "Items",
        }

    def link_collection(self) -> dict[str, str]:
        """Create the `collection` link."""
        return self.collection_link()


@attr.s
class ItemLinks(CollectionLinksBase):
    """Create inferred links specific to items."""

    item_id: str = attr.ib()
    retrieve_body: dict[str, Any] | None = attr.ib()
    extension_names: list[str] = attr.ib(factory=list)

    def link_self(self) -> dict[str, str]:
        """Create the self link.

        A search filtered by ``federation:backends`` must keep that filter on
        the item, or the next GET uses the preferred provider instead.
        """
        href = self.resolve(f"collections/{self.collection_id}/items/{self.item_id}")
        backend = self._requested_federation_backend()
        if backend:
            href = merge_params(href, self._federation_backend_params(backend))
        return {
            "rel": Relations.self.value,
            "type": MimeTypes.geojson.value,
            "href": href,
            "title": "Original item link",
        }

    def _federation_backend_params(self, backend: str) -> dict[str, list[str]]:
        """Express the provider filter with an extension enabled on item requests."""
        if "QueryExtension" in self.extension_names:
            query_json = orjson.dumps({"federation:backends": {"eq": backend}}).decode()
            return {"query": [quote(query_json)]}
        if "FilterExtension" in self.extension_names:
            # GET requests only accept CQL2 text, not CQL2 JSON
            return {"filter": [quote(f"federation:backends='{backend}'")], "filter-lang": ["cql2-text"]}
        return {}

    def _requested_federation_backend(self) -> str | None:
        """Return the provider the caller asked for, if any."""
        state = getattr(self.request, "state", None)
        eodag_args = getattr(state, "eodag_args", None)
        if not isinstance(eodag_args, dict):
            return None
        backend = eodag_args.get("provider")
        if isinstance(backend, str) and backend:
            return backend
        return None

    def link_collection(self) -> dict[str, str]:
        """Create the `collection` link."""
        return self.collection_link()

    def collection_order_extension_link_retrieve(self) -> dict[str, Any] | None:
        """Create the `retrieve` link."""
        href = self.resolve(f"collections/{self.collection_id}/order")
        link = {
            "rel": "retrieve",
            "type": MimeTypes.geojson.value,
            "href": href,
            "method": "POST",
            "title": "Retrieve",
        }
        if self.retrieve_body:
            link["body"] = self.retrieve_body

        return link

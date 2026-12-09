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
"""Collections tests."""

import pytest
from eodag.api.collection import Collection, CollectionsList
from stac_pydantic.collection import Extent, SpatialExtent, TimeInterval

from stac_fastapi.eodag.config import get_settings


async def test_collection(
    request_valid,
    defaults,
    mock_stac_discover_queryables,
    mock_token_authenticate,
    mock_aws_authenticate,
    mock_oidc_refresh_token_base_init,
    mock_oidc_token_exchange_auth_authenticate,
):
    """Requesting a collection through eodag server should return a valid response"""
    result = await request_valid(f"collections/{defaults.collection}")
    assert result["id"] == defaults.collection
    assert all(isinstance(v, list) for v in result["summaries"].values())
    assert len(result["summaries"]["federation:backends"]) > 0
    for link in result["links"]:
        assert link["rel"] in ["self", "root", "items", "license", "http://www.opengis.net/def/rel/ogc/1.0/queryables"]


async def test_collection_merges_external_stac_collection(app_client, mock_list_collections, app, mocker):
    """A collection response should merge its external STAC collection metadata."""
    collection = Collection(
        id="S2_MSI_L1C",
        title="EODAG title",
        description="EODAG description",
        keywords=["eodag-keyword"],
        platform="Sentinel-2",
    )
    mock_list_collections.return_value = CollectionsList([collection])
    mocker.patch.dict(
        app.state.ext_stac_collections,
        {
            "S2_MSI_L1C": {
                "title": "External title",
                "description": "External description",
                "keywords": ["external-keyword"],
                "summaries": {"platform": ["Sentinel-2", "Sentinel-2B"]},
            }
        },
    )

    response = await app_client.get("/collections/S2_MSI_L1C")

    assert response.status_code == 200
    result = response.json()
    assert result["title"] == "External title"
    assert result["description"] == "External description"
    assert result["keywords"] == ["eodag-keyword", "external-keyword"]
    assert result["summaries"]["platform"] == ["Sentinel-2", "Sentinel-2B"]
    assert result["summaries"]["federation:backends"]


async def test_list_collections(app_client, mock_list_collections):
    """A simple request to list collections must succeed"""
    collection1 = Collection(id="S2_MSI_L1C", title="SENTINEL2 Level-1C")
    collection2 = Collection(id="S2_MSI_L2A", title="SENTINEL2 Level-2A")
    collections_list = CollectionsList([collection1, collection2])
    mock_list_collections.return_value = collections_list

    r = await app_client.get("/collections")
    assert mock_list_collections.called
    assert r.status_code == 200
    result = r.json()
    assert ["S2_MSI_L1C", "S2_MSI_L2A"] == [col["id"] for col in result.get("collections", [])]

    assert len(result["links"]) == 2
    assert result["links"][0] == {
        "rel": "root",
        "type": "application/json",
        "href": "http://testserver/",
        "title": get_settings().stac_fastapi_title,
    }
    assert result["links"][1] == {
        "rel": "self",
        "type": "application/json",
        "href": "http://testserver/collections",
        "title": "Current Page",
    }


async def test_search_collections_freetext_ok(app_client, mock_list_collections, mock_guess_collection):
    """A collections free-text search must succeed"""
    collection1 = Collection(id="S2_MSI_L1C", title="SENTINEL2 Level-1C")
    collection2 = Collection(id="S2_MSI_L2A")
    collections_list = CollectionsList([collection1, collection2])
    mock_list_collections.return_value = collections_list
    mock_guess_collection.return_value = CollectionsList([collection1])

    r = await app_client.get("/collections?q=TERM1,TERM2")
    assert mock_list_collections.called
    mock_guess_collection.assert_called_once_with(free_text="TERM1 AND TERM2", start_date=None, end_date=None)
    assert r.status_code == 200
    assert ["S2_MSI_L1C"] == [col["id"] for col in r.json().get("collections", [])]


async def test_search_collections_freetext_nok(app_client, mock_list_collections):
    """A collections free-text search with a not supported filter must return all collections"""
    collection1 = Collection(id="S2_MSI_L1C", title="SENTINEL2 Level-1C")
    collection2 = Collection(id="S2_MSI_L2A", title="SENTINEL2 Level-2A")
    mock_list_collections.return_value = CollectionsList([collection1, collection2])
    r = await app_client.get("/collections?gibberish=gibberish")
    assert mock_list_collections.called
    assert r.status_code == 200
    assert ["S2_MSI_L1C", "S2_MSI_L2A"] == [col["id"] for col in r.json().get("collections", [])]


async def test_search_collections_query(app_client, mock_list_collections):
    """A collections query search must succeed"""
    collection1 = Collection(id="S2_MSI_L1C", title="SENTINEL2 Level-1C")
    collection2 = Collection(id="S2_MSI_L2A", title="SENTINEL2 Level-2A")
    mock_list_collections.return_value = CollectionsList([collection1, collection2])
    r = await app_client.get('/collections?query={"federation:backends":{"eq":"cop_dataspace"}}')

    mock_list_collections.assert_called_once_with(provider="cop_dataspace", fetch_providers=False)
    assert r.status_code == 200
    assert ["S2_MSI_L1C", "S2_MSI_L2A"] == [col["id"] for col in r.json().get("collections", [])]


async def test_search_collections_bbox(app_client, mock_list_collections, mocker, app):
    """A collections bbox search must succeed"""
    collection1 = Collection(id="S2_MSI_L1C", title="SENTINEL2 Level-1C")
    collection2 = Collection(id="S2_MSI_L2A", title="SENTINEL2 Level-2A")
    collection3 = Collection(id="S1_SAR_GRD", title="SENTINEL1 GRD")
    mock_list_collections.return_value = CollectionsList([collection1, collection2, collection3])

    mocker.patch.dict(
        app.state.ext_stac_collections,
        {
            "S2_MSI_L2A": {"extent": {"spatial": {"bbox": [[20, 20, 30, 30]]}}},
            "S1_SAR_GRD": {"extent": {"spatial": {"bbox": [[0, 0, 10, 10]]}}},
        },
    )
    r = await app_client.get("/collections?bbox=-5,0,0,5")

    assert r.status_code == 200
    assert ["S2_MSI_L1C", "S1_SAR_GRD"] == [col["id"] for col in r.json().get("collections", [])]


async def test_search_collections_datetime(app_client, mock_list_collections, mock_guess_collection):
    """A collections datetime search must succeed"""
    temp_extent = TimeInterval(interval=[["2015-06-23T00:00:00Z", None]])
    spatial_ext = SpatialExtent(bbox=[[-180.0, -90.0, 180.0, 90.0]])
    collection1 = Collection(
        id="S2_MSI_L1C", title="SENTINEL2 Level-1C", extent=Extent(temporal=temp_extent, spatial=spatial_ext)
    )
    mock_list_collections.return_value = CollectionsList([collection1])
    mock_guess_collection.return_value = CollectionsList([collection1])

    start = "2014-01-01T00:00:00Z"
    end = "2016-01-01T00:00:00Z"

    r = await app_client.get(f"/collections?datetime={start}/{end}")

    assert mock_list_collections.called
    mock_guess_collection.assert_called_once_with(free_text="", start_date=start, end_date=end)
    assert r.status_code == 200
    assert ["S2_MSI_L1C"] == [col["id"] for col in r.json().get("collections", [])]


async def test_collections_pagination_default_and_custom_limits(app_client, mock_list_collections):
    """
    Test pagination behavior for collections with default and custom limits.

    This test ensures that:
    - The default limit is applied when no limit parameter is provided.
    - Custom limits adjust the number of returned collections.
    - Pagination links are generated correctly based on the number of collections returned.
    """

    collections = []
    for i in range(12):
        collections.append(
            Collection(
                **{
                    "id": f"sample_collection{i}",
                    "title": f"Sample Collection {i}",
                }
            )
        )

    mock_list_collections.return_value = CollectionsList(collections)

    # Default limit returns 10 collections and correct pagination links (next, root, self)
    r = await app_client.get("/collections")
    assert r.status_code == 200
    assert r.json()["numberReturned"] == 10  # limit by default
    assert r.json()["numberMatched"] == len(collections)
    cols = r.json()["collections"]
    assert len(cols) == 10
    links = r.json()["links"]
    assert {"next", "root", "self"} == {link["rel"] for link in links}

    # Custom limit parameter adjusts returned collections and changes pagination links (there should not be a next link)
    limit = 12
    r = await app_client.get("/collections", params={"limit": limit})
    assert r.status_code == 200
    assert r.json()["numberReturned"] == limit
    assert r.json()["numberMatched"] == len(collections)
    cols = r.json()["collections"]
    assert len(cols) == limit
    links = r.json()["links"]
    assert {"root", "self"} == {link["rel"] for link in links}


async def test_collections_pagination_with_offset_and_limit(app_client, mock_list_collections):
    """
      Test pagination behavior for collections with offset and limit parameters.

    This test ensures that:
    - Pagination works correctly with offset and limit combinations.
    - The correct number of collections is returned based on pagination parameters.
    - Pagination links ('next', 'previous', 'first', 'self', 'root') are generated appropriately depending on context.
    """
    collection1 = Collection(id="S2_MSI_L1C", title="SENTINEL2 Level-1C")
    collection2 = Collection(id="S2_MSI_L2A", title="SENTINEL2 Level-2A")
    mock_list_collections.return_value = CollectionsList([collection1, collection2])

    # Default pagination with only 2 collections
    r = await app_client.get("/collections")
    links = r.json()["links"]
    assert r.json()["numberReturned"] == 2
    assert r.json()["numberMatched"] == 2
    cols = r.json()["collections"]
    assert len(cols) == 2
    assert {"root", "self"} == {link["rel"] for link in links}

    # limit should be positive
    r = await app_client.get("/collections", params={"limit": 0})
    assert r.status_code == 400

    # limit=1 and default offset, we should have a next link
    r = await app_client.get(
        "/collections",
        params={"limit": 1},
    )
    cols = r.json()["collections"]
    links = r.json()["links"]
    assert len(cols) == 1
    assert cols[0]["id"] == "S2_MSI_L1C"
    assert {"root", "self", "next"} == {link["rel"] for link in links}
    next_link = list(filter(lambda link: link["rel"] == "next", links))[0]
    assert next_link["href"].endswith("?limit=1&offset=1")

    # limit=2 and default offset, there should not be a next, previous and first link
    r = await app_client.get(
        "/collections",
        params={"limit": 2},
    )
    cols = r.json()["collections"]
    links = r.json()["links"]
    assert len(cols) == 2
    assert cols[0]["id"] == "S2_MSI_L1C"
    assert cols[1]["id"] == "S2_MSI_L2A"
    assert {"root", "self"} == {link["rel"] for link in links}

    # limit=3 and default offset, there should not be a next, previous and first link
    r = await app_client.get(
        "/collections",
        params={"limit": 3},
    )
    cols = r.json()["collections"]
    links = r.json()["links"]
    assert len(cols) == 2
    assert cols[0]["id"] == "S2_MSI_L1C"
    assert cols[1]["id"] == "S2_MSI_L2A"
    assert {"root", "self"} == {link["rel"] for link in links}

    # offset=3 and default limit, because there are 2 collections, we should have all links except next link
    r = await app_client.get(
        "/collections",
        params={"offset": 3},
    )
    cols = r.json()["collections"]
    links = r.json()["links"]
    assert len(cols) == 0
    assert {"root", "self", "previous", "first"} == {link["rel"] for link in links}
    prev_link = list(filter(lambda link: link["rel"] == "previous", links))[0]
    assert prev_link["href"].endswith("offset=0&limit=10")
    first_link = list(filter(lambda link: link["rel"] == "first", links))[0]
    assert first_link["href"].endswith("offset=0&limit=10")

    # offset=3 and limit=1, we should have a previous and first link and no next link
    r = await app_client.get(
        "/collections",
        params={"limit": 1, "offset": 3},
    )
    cols = r.json()["collections"]
    links = r.json()["links"]
    assert len(cols) == 0
    assert {"root", "self", "previous", "first"} == {link["rel"] for link in links}
    prev_link = list(filter(lambda link: link["rel"] == "previous", links))[0]
    assert prev_link["href"].endswith("?limit=1&offset=2")
    first_link = list(filter(lambda link: link["rel"] == "first", links))[0]
    assert first_link["href"].endswith("?limit=1&offset=0")

    # limit=2 and offset=3, we should have all links except next link
    r = await app_client.get(
        "/collections",
        params={"limit": 2, "offset": 3},
    )
    cols = r.json()["collections"]
    links = r.json()["links"]
    assert len(cols) == 0
    assert {"root", "self", "previous", "first"} == {link["rel"] for link in links}
    prev_link = list(filter(lambda link: link["rel"] == "previous", links))[0]
    assert prev_link["href"].endswith("?limit=2&offset=1")
    first_link = list(filter(lambda link: link["rel"] == "first", links))[0]
    assert first_link["href"].endswith("?limit=2&offset=0")

    # offset=1 and limit=1, we should have all links except next link
    r = await app_client.get(
        "/collections",
        params={"offset": 1, "limit": 1},
    )
    cols = r.json()["collections"]
    links = r.json()["links"]
    assert len(cols) == 1
    assert cols[0]["id"] == "S2_MSI_L2A"
    assert {"root", "self", "previous", "first"} == {link["rel"] for link in links}
    prev_link = list(filter(lambda link: link["rel"] == "previous", links))[0]
    assert "offset" in prev_link["href"]
    first_link = list(filter(lambda link: link["rel"] == "first", links))[0]
    assert first_link["href"].endswith("?offset=0&limit=1")

    # offset=0 and default limit, we should not have next, previous and first link
    r = await app_client.get(
        "/collections",
        params={"offset": 0},
    )
    cols = r.json()["collections"]
    links = r.json()["links"]
    assert len(cols) == 2
    assert {"root", "self"} == {link["rel"] for link in links}

    # offset=0 and limit=1, we should have a next link and no previous and first link
    r = await app_client.get(
        "/collections",
        params={"offset": 0, "limit": 1},
    )
    cols = r.json()["collections"]
    links = r.json()["links"]
    assert len(cols) == 1
    assert cols[0]["id"] == "S2_MSI_L1C"
    assert {"root", "self", "next"} == {link["rel"] for link in links}
    next_link = list(filter(lambda link: link["rel"] == "next", links))[0]
    assert next_link["href"].endswith("?offset=1&limit=1")


@pytest.mark.parametrize(
    "path",
    [
        "collections/{collection}",
        "collections/{collection}/items",
        "collections/{collection}/items/foo",
        "search?collections={collection}",
        "collections",
    ],
)
async def test_root_link(request_valid_raw, app_client, defaults, mock_stac_discover_queryables, path):
    """Responses must include exactly one link to the API root"""
    response = await request_valid_raw(path.format(collection=defaults.collection))
    result = response.json()

    assert [link for link in result["links"] if link["rel"] == "root"] == [
        {
            "rel": "root",
            "type": "application/json",
            "href": str(app_client.base_url.join("/")),
            "title": get_settings().stac_fastapi_title,
        }
    ]

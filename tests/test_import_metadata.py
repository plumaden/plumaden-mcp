"""MCP-side plumbing for import metadata: canonical_url and backdated published_at."""

from unittest.mock import MagicMock

import pytest
import responses

from plumaden_mcp.client import PlumadenClient
from plumaden_mcp.server import handle_edit_post, handle_post

pytestmark = pytest.mark.unit


@pytest.fixture
def client():
    return PlumadenClient(
        base_url="https://api.example.com/api/v1/",
        api_token="plm_testkey",
        receipt_file=None,
    )


@pytest.fixture
def mock_client():
    client = MagicMock()
    client.api_token = "plm_testkey"
    client.create_post.return_value = {
        "id": 7,
        "slug": "an-article-from-2019",
        "title": "An Article From 2019",
        "status": "published",
    }
    client.update_post.return_value = {"id": 7, "slug": "post", "status": "published"}
    return client


class TestClientPassthrough:
    @responses.activate
    def test_create_post_sends_import_metadata(self, client):
        responses.add(
            responses.POST,
            "https://api.example.com/api/v1/posts/",
            json={"id": 1, "slug": "s", "title": "t", "status": "published"},
            status=201,
        )

        client.create_post(
            title="Imported",
            content_markdown="body",
            canonical_url="https://example.com/original",
            published_at="2019-04-12T09:00:00Z",
        )

        body = responses.calls[0].request.body
        assert b'"canonical_url": "https://example.com/original"' in body
        assert b'"published_at": "2019-04-12T09:00:00Z"' in body

    @responses.activate
    def test_create_post_omits_unset_metadata(self, client):
        responses.add(
            responses.POST,
            "https://api.example.com/api/v1/posts/",
            json={"id": 1, "slug": "s", "title": "t", "status": "published"},
            status=201,
        )

        client.create_post(title="Native", content_markdown="body")

        body = responses.calls[0].request.body
        assert b"canonical_url" not in body
        assert b"published_at" not in body

    @responses.activate
    def test_update_post_can_set_and_clear_canonical_url(self, client):
        responses.add(
            responses.PATCH,
            "https://api.example.com/api/v1/posts/post/",
            json={"id": 1, "slug": "post", "status": "published"},
            status=200,
        )

        client.update_post("post", canonical_url="https://example.com/moved")
        assert b'"canonical_url": "https://example.com/moved"' in responses.calls[0].request.body

        client.update_post("post", canonical_url="")
        assert b'"canonical_url": ""' in responses.calls[1].request.body


class TestHandlerPassthrough:
    @pytest.mark.asyncio
    async def test_post_forwards_import_metadata(self, mock_client):
        await handle_post(
            mock_client,
            {
                "title": "An Article From 2019",
                "content_markdown": "body",
                "canonical_url": "https://example.com/original",
                "published_at": "2019-04-12T09:00:00Z",
            },
        )

        kwargs = mock_client.create_post.call_args.kwargs
        assert kwargs["canonical_url"] == "https://example.com/original"
        assert kwargs["published_at"] == "2019-04-12T09:00:00Z"

    @pytest.mark.asyncio
    async def test_post_sends_none_when_metadata_absent(self, mock_client):
        await handle_post(mock_client, {"title": "Native", "content_markdown": "body"})

        kwargs = mock_client.create_post.call_args.kwargs
        assert kwargs["canonical_url"] is None
        assert kwargs["published_at"] is None

    @pytest.mark.asyncio
    async def test_edit_post_forwards_canonical_url(self, mock_client):
        await handle_edit_post(
            mock_client, {"slug": "post", "canonical_url": "https://example.com/moved"}
        )

        assert mock_client.update_post.call_args.kwargs["canonical_url"] == (
            "https://example.com/moved"
        )

    @pytest.mark.asyncio
    async def test_edit_post_accepts_empty_canonical_url_as_a_clear(self, mock_client):
        result = await handle_edit_post(mock_client, {"slug": "post", "canonical_url": ""})

        assert not result.isError
        assert mock_client.update_post.call_args.kwargs["canonical_url"] == ""

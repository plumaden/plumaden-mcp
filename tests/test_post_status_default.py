"""plumaden_post saves a draft unless told to publish, matching the remote create_post."""

import inspect
from unittest.mock import MagicMock

import pytest

from plumaden_mcp.client import PlumadenClient
from plumaden_mcp.server import handle_post

pytestmark = pytest.mark.unit


@pytest.fixture
def mock_client():
    client = MagicMock()
    client.api_token = "plm_testkey"
    client.create_post.return_value = {"id": 1, "slug": "s", "title": "t", "status": "draft"}
    return client


@pytest.mark.asyncio
async def test_post_without_status_is_a_draft(mock_client):
    await handle_post(mock_client, {"title": "t", "content_markdown": "body"})
    assert mock_client.create_post.call_args.kwargs["status"] == "draft"


@pytest.mark.asyncio
async def test_post_can_still_publish_explicitly(mock_client):
    await handle_post(mock_client, {"title": "t", "content_markdown": "b", "status": "published"})
    assert mock_client.create_post.call_args.kwargs["status"] == "published"


@pytest.mark.asyncio
async def test_unknown_status_is_refused_not_published(mock_client):
    result = await handle_post(
        mock_client, {"title": "t", "content_markdown": "b", "status": "live"}
    )
    assert result.isError
    mock_client.create_post.assert_not_called()


def test_sdk_client_defaults_to_draft():
    default = inspect.signature(PlumadenClient.create_post).parameters["status"].default
    assert default == "draft"

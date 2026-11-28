"""The plumaden://publishing-guide MCP resource and the batch-safe post plumbing."""

from unittest.mock import MagicMock

import pytest
import responses

from plumaden_mcp import server as mcp_server
from plumaden_mcp.client import PlumadenClient
from plumaden_mcp.server import (
    RESOURCE_PUBLISHING_GUIDE,
    handle_edit_post,
    handle_post,
    load_publishing_guide,
)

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
        "id": 1,
        "slug": "imported",
        "title": "Imported",
        "status": "published",
    }
    client.update_post.return_value = {"id": 1, "slug": "imported", "status": "published"}
    return client


class TestPublishingGuide:
    def test_guide_ships_with_the_package(self):
        guide = load_publishing_guide()
        assert guide != mcp_server._PUBLISHING_GUIDE_FALLBACK
        assert guide.startswith("# Publishing to Plumaden")

    def test_guide_covers_every_house_rule(self):
        guide = load_publishing_guide().lower()
        for topic in (
            "content_markdown",
            "teaser",
            "tags",
            "usdc",
            "plumaden_upload_image",
            "published_at",
            "canonical_url",
            "suppress_notifications",
            "note",
        ):
            assert topic in guide, f"publishing guide never mentions {topic}"

    def test_fallback_when_the_packaged_file_is_missing(self, monkeypatch):
        def boom(_name):
            raise FileNotFoundError("wheel is missing package data")

        monkeypatch.setattr("importlib.resources.files", boom)

        guide = load_publishing_guide()

        assert guide == mcp_server._PUBLISHING_GUIDE_FALLBACK
        assert "suppress_notifications" in guide


class TestResourceRegistration:
    def test_server_registers_the_resource_handlers(self):
        server = mcp_server.create_server(base_url="https://api.example.com/api/v1/")

        import mcp.types as types

        assert types.ListResourcesRequest in server.request_handlers
        assert types.ReadResourceRequest in server.request_handlers

    def test_capabilities_advertise_resources(self):
        server = mcp_server.create_server(base_url="https://api.example.com/api/v1/")

        capabilities = server.get_capabilities(
            notification_options=type(
                "Opts",
                (),
                {"prompts_changed": False, "resources_changed": False, "tools_changed": False},
            )(),
            experimental_capabilities={},
        )

        assert capabilities.resources is not None

    @pytest.mark.asyncio
    async def test_list_resources_returns_the_guide(self):
        import mcp.types as types

        server = mcp_server.create_server(base_url="https://api.example.com/api/v1/")
        handler = server.request_handlers[types.ListResourcesRequest]

        result = await handler(types.ListResourcesRequest(method="resources/list"))

        uris = [str(r.uri) for r in result.root.resources]
        assert any(uri.startswith(RESOURCE_PUBLISHING_GUIDE) for uri in uris)

    @pytest.mark.asyncio
    async def test_read_resource_returns_markdown(self):
        import mcp.types as types

        server = mcp_server.create_server(base_url="https://api.example.com/api/v1/")
        handler = server.request_handlers[types.ReadResourceRequest]

        result = await handler(
            types.ReadResourceRequest(
                method="resources/read",
                params=types.ReadResourceRequestParams(uri=RESOURCE_PUBLISHING_GUIDE),
            )
        )

        contents = result.root.contents[0]
        assert contents.mimeType == "text/markdown"
        assert "suppress_notifications" in contents.text

    @pytest.mark.asyncio
    async def test_read_resource_rejects_an_unknown_uri(self):
        import mcp.types as types

        server = mcp_server.create_server(base_url="https://api.example.com/api/v1/")
        handler = server.request_handlers[types.ReadResourceRequest]

        with pytest.raises(ValueError, match="Unknown resource"):
            await handler(
                types.ReadResourceRequest(
                    method="resources/read",
                    params=types.ReadResourceRequestParams(uri="plumaden://nope"),
                )
            )


class TestSuppressNotificationsPlumbing:
    @pytest.mark.asyncio
    async def test_forwarded_when_set(self, mock_client):
        await handle_post(
            mock_client,
            {
                "title": "Imported",
                "content_markdown": "body",
                "suppress_notifications": True,
            },
        )

        assert mock_client.create_post.call_args.kwargs["suppress_notifications"] is True

    @pytest.mark.asyncio
    async def test_left_to_the_server_when_unset(self, mock_client):
        """None means "server decides" — quiet for backdated imports, noisy otherwise."""
        await handle_post(mock_client, {"title": "Native", "content_markdown": "body"})

        assert mock_client.create_post.call_args.kwargs["suppress_notifications"] is None

    @pytest.mark.asyncio
    async def test_explicit_false_is_forwarded(self, mock_client):
        await handle_post(
            mock_client,
            {
                "title": "Imported",
                "content_markdown": "body",
                "published_at": "2019-04-12T09:00:00Z",
                "suppress_notifications": False,
            },
        )

        assert mock_client.create_post.call_args.kwargs["suppress_notifications"] is False

    @pytest.mark.asyncio
    async def test_edit_post_forwards_the_flag(self, mock_client):
        await handle_edit_post(
            mock_client,
            {"slug": "imported", "status": "published", "suppress_notifications": True},
        )

        assert mock_client.update_post.call_args.kwargs["suppress_notifications"] is True

    @responses.activate
    def test_client_omits_the_flag_when_none(self, client):
        responses.add(
            responses.POST,
            "https://api.example.com/api/v1/posts/",
            json={"id": 1, "slug": "s", "title": "t", "status": "published"},
            status=201,
        )

        client.create_post(title="t", content_markdown="body")

        assert b"suppress_notifications" not in responses.calls[0].request.body

    @responses.activate
    def test_client_sends_false_explicitly(self, client):
        responses.add(
            responses.POST,
            "https://api.example.com/api/v1/posts/",
            json={"id": 1, "slug": "s", "title": "t", "status": "published"},
            status=201,
        )

        client.create_post(title="t", content_markdown="body", suppress_notifications=False)

        assert b'"suppress_notifications": false' in responses.calls[0].request.body

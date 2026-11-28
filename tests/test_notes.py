"""Notes (post_type="note") on the MCP surface.

Notes carry no title, so every rendered label has to fall back to the author,
and post_type has to survive parsing, formatting, and structured output.
"""

from unittest.mock import MagicMock

import pytest
import responses

from plumaden_mcp.client import PlumadenClient, PostDetail, PostSummary
from plumaden_mcp.server import (
    _display_title,
    _post_detail_data,
    _post_summary_data,
    format_post_detail,
    format_post_list,
    handle_catalog,
    handle_edit_post,
    handle_list,
    handle_my_posts,
    handle_post,
    handle_search,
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
    return client


@pytest.fixture
def note_summary():
    return PostSummary(
        id=9,
        slug="a1b2c3d4",
        title="",
        teaser="Shipped the notes API today.",
        author_handle="alice",
        is_premium=False,
        post_type="note",
    )


@pytest.fixture
def note_detail():
    return PostDetail(
        id=9,
        slug="a1b2c3d4",
        title="",
        content_html="<p>Shipped the notes API today.</p>",
        teaser_html="<p>Shipped the notes API today.</p>",
        author_handle="alice",
        is_premium=False,
        can_view_full=True,
        post_type="note",
    )


class TestParsing:
    @responses.activate
    def test_summary_parses_post_type(self, client):
        responses.add(
            responses.GET,
            "https://api.example.com/api/v1/posts/",
            json={
                "results": [
                    {
                        "id": 9,
                        "slug": "a1b2c3d4",
                        "title": "",
                        "post_type": "note",
                        "teaser_html": "A note",
                        "author": {"handle": "alice"},
                        "is_premium": False,
                    }
                ]
            },
            status=200,
        )

        posts = client.list_posts()

        assert posts[0].post_type == "note"
        assert posts[0].title == ""

    @responses.activate
    def test_summary_defaults_to_article(self, client):
        """An older server that omits post_type must not break the client."""
        responses.add(
            responses.GET,
            "https://api.example.com/api/v1/posts/",
            json={
                "results": [
                    {
                        "id": 1,
                        "slug": "test-post",
                        "title": "Test Post",
                        "teaser_html": "A teaser",
                        "author": {"handle": "alice"},
                        "is_premium": False,
                    }
                ]
            },
            status=200,
        )

        assert client.list_posts()[0].post_type == "article"

    @responses.activate
    def test_detail_parses_post_type(self, client):
        responses.add(
            responses.GET,
            "https://api.example.com/api/v1/posts/a1b2c3d4/",
            json={
                "id": 9,
                "slug": "a1b2c3d4",
                "title": "",
                "post_type": "note",
                "content_html": "<p>A note</p>",
                "author": {"handle": "alice"},
                "is_premium": False,
                "can_view_full": True,
            },
            status=200,
        )

        post = client.get_post("a1b2c3d4")

        assert post is not None
        assert post.post_type == "note"

    @responses.activate
    def test_list_posts_sends_post_type_filter(self, client):
        responses.add(
            responses.GET,
            "https://api.example.com/api/v1/posts/",
            json={"results": []},
            status=200,
        )

        client.list_posts(post_type="note")

        assert "post_type=note" in responses.calls[0].request.url

    @responses.activate
    def test_search_posts_sends_post_type_filter(self, client):
        responses.add(
            responses.GET,
            "https://api.example.com/api/v1/search/",
            json={"results": []},
            status=200,
        )

        client.search_posts("anything", post_type="article")

        assert "post_type=article" in responses.calls[0].request.url

    @responses.activate
    def test_my_posts_sends_post_type_filter(self, client):
        responses.add(
            responses.GET,
            "https://api.example.com/api/v1/posts/my_posts/",
            json={"results": []},
            status=200,
        )

        client.list_my_posts(post_type="note")

        assert "post_type=note" in responses.calls[0].request.url


class TestFormatting:
    def test_format_post_list_names_the_author(self, note_summary):
        result = format_post_list([note_summary])

        assert "1. Note by @alice" in result

    def test_format_post_detail_heading_is_never_blank(self, note_detail):
        result = format_post_detail(note_detail)

        assert result.startswith("# Note by @alice")

    def test_summary_data_carries_type_and_display_title(self, note_summary):
        data = _post_summary_data(note_summary)

        assert data["post_type"] == "note"
        assert data["title"] == ""
        assert data["display_title"] == "Note by @alice"

    def test_detail_data_carries_type_and_display_title(self, note_detail):
        data = _post_detail_data(note_detail)

        assert data["post_type"] == "note"
        assert data["display_title"] == "Note by @alice"


class TestFiltersAreThreadedThrough:
    @pytest.mark.asyncio
    async def test_list_passes_post_type(self, mock_client, note_summary):
        mock_client.list_posts.return_value = [note_summary]

        result = await handle_list(mock_client, {"post_type": "note"})

        mock_client.list_posts.assert_called_once_with(page=1, page_size=10, post_type="note")
        assert result.structuredContent["posts"][0]["post_type"] == "note"

    @pytest.mark.asyncio
    async def test_list_ignores_unknown_post_type(self, mock_client, note_summary):
        mock_client.list_posts.return_value = [note_summary]

        await handle_list(mock_client, {"post_type": "novella"})

        assert mock_client.list_posts.call_args.kwargs["post_type"] is None

    @pytest.mark.asyncio
    async def test_search_passes_post_type(self, mock_client, note_summary):
        mock_client.search_posts.return_value = [note_summary]

        await handle_search(mock_client, {"query": "notes", "post_type": "note"})

        assert mock_client.search_posts.call_args.kwargs["post_type"] == "note"

    @pytest.mark.asyncio
    async def test_catalog_passes_post_type(self, mock_client):
        mock_client.api_get.return_value = {"results": [], "count": 0}

        await handle_catalog(mock_client, {"post_type": "note"})

        assert mock_client.api_get.call_args.kwargs["params"]["post_type"] == "note"

    @pytest.mark.asyncio
    async def test_my_posts_passes_post_type(self, mock_client):
        mock_client.list_my_posts.return_value = {"count": 0, "results": []}

        await handle_my_posts(mock_client, {"post_type": "note"})

        assert mock_client.list_my_posts.call_args.kwargs["post_type"] == "note"


class TestNoteOutputLabels:
    @pytest.mark.asyncio
    async def test_catalog_renders_display_title(self, mock_client):
        mock_client.api_get.return_value = {
            "count": 1,
            "page": 1,
            "total_pages": 1,
            "results": [
                {
                    "slug": "a1b2c3d4",
                    "title": "",
                    "display_title": "Note by @alice",
                    "post_type": "note",
                    "author_handle": "alice",
                    "teaser": "A note",
                }
            ],
        }

        result = await handle_catalog(mock_client, {})

        assert "1. Note by @alice" in result.content[0].text

    @pytest.mark.asyncio
    async def test_my_posts_renders_display_title(self, mock_client):
        mock_client.list_my_posts.return_value = {
            "count": 1,
            "results": [
                {
                    "slug": "a1b2c3d4",
                    "title": "",
                    "post_type": "note",
                    "status": "published",
                    "author": {"handle": "alice"},
                }
            ],
        }

        result = await handle_my_posts(mock_client, {})

        assert "[PUBLISHED] Note by @alice" in result.content[0].text

    @pytest.mark.asyncio
    async def test_edit_post_does_not_report_a_blank_title(self, mock_client):
        """The update response carries no author, so a note is named by its type."""
        mock_client.update_post.return_value = {
            "slug": "a1b2c3d4",
            "title": "",
            "post_type": "note",
            "status": "published",
        }

        result = await handle_edit_post(
            mock_client, {"slug": "a1b2c3d4", "content_markdown": "edited"}
        )

        text = result.content[0].text
        assert text.startswith("Note updated")
        assert "Post updated: \n" not in text


class TestUntitledArticleLabels:
    """An untitled article is a draft in progress, never somebody's note."""

    @pytest.fixture
    def untitled_article_summary(self):
        return PostSummary(
            id=11,
            slug="work-in-progress",
            title="",
            teaser="Half a thought.",
            author_handle="alice",
            is_premium=False,
        )

    @pytest.mark.parametrize(
        ("post_type", "status", "expected"),
        [
            ("note", None, "Note by @alice"),
            ("note", "draft", "Note by @alice"),
            ("article", "draft", "Untitled draft"),
            ("article", "published", "Untitled post"),
            ("article", None, "Untitled post"),
        ],
    )
    def test_fallback_is_type_aware(self, post_type, status, expected):
        assert _display_title("", "alice", post_type, status) == expected

    def test_a_real_title_always_wins(self):
        assert _display_title("Long Form", "alice", "article", "draft") == "Long Form"

    def test_format_post_list_does_not_call_it_a_note(self, untitled_article_summary):
        result = format_post_list([untitled_article_summary])

        assert "1. Untitled post" in result
        assert "Note by @" not in result

    def test_format_post_detail_does_not_call_it_a_note(self):
        post = PostDetail(
            id=11,
            slug="work-in-progress",
            title="",
            content_html="<p>Half a thought.</p>",
            teaser_html="",
            author_handle="alice",
            is_premium=False,
            can_view_full=True,
        )

        assert format_post_detail(post).startswith("# Untitled post")

    def test_summary_data_does_not_call_it_a_note(self, untitled_article_summary):
        data = _post_summary_data(untitled_article_summary)

        assert data["post_type"] == "article"
        assert data["display_title"] == "Untitled post"

    @pytest.mark.asyncio
    async def test_my_posts_labels_an_untitled_draft_article(self, mock_client):
        mock_client.list_my_posts.return_value = {
            "count": 1,
            "results": [
                {
                    "slug": "work-in-progress",
                    "title": "",
                    "post_type": "article",
                    "status": "draft",
                    "author": {"handle": "alice"},
                }
            ],
        }

        result = await handle_my_posts(mock_client, {})

        text = result.content[0].text
        assert "[DRAFT] Untitled draft" in text
        assert "Note by @" not in text

    @pytest.mark.asyncio
    async def test_catalog_fallback_labels_an_untitled_article(self, mock_client):
        """No display_title in the payload (older server) — the local fallback runs."""
        mock_client.api_get.return_value = {
            "count": 1,
            "page": 1,
            "total_pages": 1,
            "results": [
                {
                    "slug": "work-in-progress",
                    "title": "",
                    "post_type": "article",
                    "author_handle": "alice",
                    "teaser": "Half a thought.",
                }
            ],
        }

        result = await handle_catalog(mock_client, {})

        text = result.content[0].text
        assert "1. Untitled post" in text
        assert "Note by @" not in text


class TestNotePublishMessage:
    @pytest.mark.asyncio
    async def test_published_note_says_published(self, mock_client):
        mock_client.create_post.return_value = {
            "slug": "a1b2c3d4",
            "title": "",
            "post_type": "note",
            "status": "published",
        }

        result = await handle_post(
            mock_client,
            {"post_type": "note", "content_markdown": "hello", "status": "published"},
        )

        assert result.isError is False
        assert "Note published" in result.content[0].text

    @pytest.mark.asyncio
    async def test_draft_note_does_not_claim_to_be_published(self, mock_client):
        """The old heuristic read 'Note published … Status: draft'."""
        mock_client.create_post.return_value = {
            "slug": "a1b2c3d4",
            "title": "",
            "post_type": "note",
            "status": "draft",
        }

        result = await handle_post(
            mock_client,
            {"post_type": "note", "content_markdown": "hello", "status": "draft"},
        )

        text = result.content[0].text
        assert "Note published" not in text
        assert "Note saved as draft" in text
        assert "Status: draft" in text

    @pytest.mark.asyncio
    async def test_article_still_reports_its_title(self, mock_client):
        mock_client.create_post.return_value = {
            "slug": "long-form",
            "title": "Long Form",
            "post_type": "article",
            "status": "published",
        }

        result = await handle_post(mock_client, {"title": "Long Form", "content_markdown": "body"})

        assert "Post created: Long Form" in result.content[0].text

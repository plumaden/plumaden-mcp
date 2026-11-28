"""Tests for the MCP image upload path (client method + plumaden_upload_image tool)."""

import base64
import json
from unittest.mock import MagicMock

import pytest
import requests
import responses

from plumaden_mcp.client import PlumadenClient, sniff_image_mime
from plumaden_mcp.server import handle_upload_image

pytestmark = pytest.mark.unit


# 1x1 PNG / GIF / JPEG headers — enough for magic-byte sniffing.
PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
)
GIF_BYTES = b"GIF89a\x01\x00\x01\x00\x00\xff\x00,"
JPEG_BYTES = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01"
WEBP_BYTES = b"RIFF\x24\x00\x00\x00WEBPVP8 "


@pytest.fixture
def client():
    return PlumadenClient(
        base_url="https://api.example.com/api/v1/",
        api_token="plm_testkey",
        receipt_file=None,
    )


def _result_text(result):
    return result.content[0].text


def _result_data(result):
    """Parse the compact JSON block appended to every tool result."""
    body = _result_text(result)
    return json.loads(body.rsplit("```json\n", 1)[1].split("\n```")[0])


class TestSniffImageMime:
    def test_recognizes_supported_formats(self):
        assert sniff_image_mime(PNG_BYTES) == "image/png"
        assert sniff_image_mime(GIF_BYTES) == "image/gif"
        assert sniff_image_mime(JPEG_BYTES) == "image/jpeg"
        assert sniff_image_mime(WEBP_BYTES) == "image/webp"

    def test_returns_none_for_unknown(self):
        assert sniff_image_mime(b"not an image at all") is None
        assert sniff_image_mime(b"") is None


class TestClientUploadImage:
    @responses.activate
    def test_posts_multipart_and_returns_url(self, client):
        responses.add(
            responses.POST,
            "https://api.example.com/api/uploads/images/",
            json={"url": "https://cdn.example.com/assets/pic.png"},
            status=201,
        )

        result = client.upload_image(PNG_BYTES, "pic.png", "image/png")

        assert result == {"url": "https://cdn.example.com/assets/pic.png"}
        request = responses.calls[0].request
        # The session pins Content-Type to application/json; the upload must
        # override it or the server sees no multipart boundary.
        assert request.headers["Content-Type"].startswith("multipart/form-data")
        assert request.headers["Authorization"] == "Bearer plm_testkey"

    def test_requires_api_token(self):
        anon = PlumadenClient(base_url="https://api.example.com/api/v1/", receipt_file=None)
        result = anon.upload_image(PNG_BYTES, "pic.png", "image/png")
        assert "error" in result
        assert "API token" in result["error"]

    def test_rejects_oversize_before_request(self, client):
        result = client.upload_image(
            b"\x89PNG\r\n\x1a\n" + b"0" * (6 * 1024 * 1024), "b.png", "image/png"
        )
        assert "error" in result
        assert "5 MB" in result["error"]

    def test_rejects_unsupported_type_before_request(self, client):
        result = client.upload_image(PNG_BYTES, "pic.svg", "image/svg+xml")
        assert "error" in result
        assert "Unsupported image type" in result["error"]

    def test_rejects_empty_data(self, client):
        result = client.upload_image(b"", "pic.png", "image/png")
        assert result == {"error": "Image data is empty"}

    @responses.activate
    def test_surfaces_server_error_envelope(self, client):
        responses.add(
            responses.POST,
            "https://api.example.com/api/uploads/images/",
            json={"error": "Uploaded file is not a valid image."},
            status=400,
        )
        result = client.upload_image(PNG_BYTES, "pic.png", "image/png")
        assert result == {"error": "Uploaded file is not a valid image."}

    @responses.activate
    def test_surfaces_scope_rejection_detail(self, client):
        responses.add(
            responses.POST,
            "https://api.example.com/api/uploads/images/",
            json={"detail": "This API key is not authorized for this operation (missing scope)."},
            status=403,
        )
        result = client.upload_image(PNG_BYTES, "pic.png", "image/png")
        assert "missing scope" in result["error"]

    def test_returns_none_on_transport_failure(self, client, monkeypatch):
        def boom(*args, **kwargs):
            raise requests.ConnectionError("down")

        monkeypatch.setattr(client.session, "request", boom)
        assert client.upload_image(PNG_BYTES, "pic.png", "image/png") is None


@pytest.fixture
def mock_client():
    client = MagicMock()
    client.api_token = "plm_testkey"
    client.upload_image.return_value = {"url": "https://cdn.example.com/a/pic.png"}
    return client


class TestHandleUploadImage:
    @pytest.mark.asyncio
    async def test_uploads_from_file_path(self, mock_client, tmp_path):
        path = tmp_path / "photo.png"
        path.write_bytes(PNG_BYTES)

        result = await handle_upload_image(mock_client, {"file_path": str(path)})

        assert not result.isError
        data = _result_data(result)
        assert data["url"] == "https://cdn.example.com/a/pic.png"
        assert data["next_action"] == "plumaden_post"
        sent_data, sent_name, sent_type = mock_client.upload_image.call_args[0]
        assert sent_data == PNG_BYTES
        assert sent_name == "photo.png"
        assert sent_type == "image/png"

    @pytest.mark.asyncio
    async def test_uploads_from_base64(self, mock_client):
        result = await handle_upload_image(
            mock_client,
            {"data_base64": base64.b64encode(GIF_BYTES).decode(), "filename": "anim.gif"},
        )

        assert not result.isError
        sent_data, sent_name, sent_type = mock_client.upload_image.call_args[0]
        assert sent_data == GIF_BYTES
        assert sent_name == "anim.gif"
        assert sent_type == "image/gif"

    @pytest.mark.asyncio
    async def test_uploads_line_wrapped_base64(self, mock_client):
        """MIME / `base64` CLI output wraps at 76 cols; inner whitespace must not 400."""
        encoded = base64.encodebytes(PNG_BYTES * 4).decode()  # newline every 76 chars
        assert "\n" in encoded.strip()
        wrapped = " \t" + encoded.replace("\n", "\r\n ") + "\n"

        result = await handle_upload_image(
            mock_client, {"data_base64": wrapped, "filename": "pic.png"}
        )

        assert not result.isError, _result_text(result)
        sent_data, _, _ = mock_client.upload_image.call_args[0]
        assert sent_data == PNG_BYTES * 4

    @pytest.mark.asyncio
    async def test_rejects_both_input_modes(self, mock_client, tmp_path):
        path = tmp_path / "photo.png"
        path.write_bytes(PNG_BYTES)
        result = await handle_upload_image(
            mock_client,
            {"file_path": str(path), "data_base64": base64.b64encode(PNG_BYTES).decode()},
        )
        assert result.isError
        assert "exactly one" in _result_text(result)
        mock_client.upload_image.assert_not_called()

    @pytest.mark.asyncio
    async def test_rejects_neither_input_mode(self, mock_client):
        result = await handle_upload_image(mock_client, {})
        assert result.isError
        assert "exactly one" in _result_text(result)

    @pytest.mark.asyncio
    async def test_requires_token(self, mock_client):
        mock_client.api_token = None
        result = await handle_upload_image(mock_client, {"file_path": "/tmp/x.png"})
        assert result.isError
        assert _result_data(result)["error"] == "auth_required"

    @pytest.mark.asyncio
    async def test_missing_file(self, mock_client, tmp_path):
        result = await handle_upload_image(mock_client, {"file_path": str(tmp_path / "nope.png")})
        assert result.isError
        assert "No such file" in _result_text(result)

    @pytest.mark.asyncio
    async def test_rejects_oversize_file_without_reading_it(self, mock_client, tmp_path):
        path = tmp_path / "big.png"
        path.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * (6 * 1024 * 1024))

        result = await handle_upload_image(mock_client, {"file_path": str(path)})

        assert result.isError
        assert "5 MB" in _result_text(result)
        mock_client.upload_image.assert_not_called()

    @pytest.mark.asyncio
    async def test_rejects_non_image_bytes(self, mock_client, tmp_path):
        path = tmp_path / "notes.png"
        path.write_bytes(b"this is a text file wearing a png hat")

        result = await handle_upload_image(mock_client, {"file_path": str(path)})

        assert result.isError
        assert _result_data(result)["error"] == "unsupported_type"
        mock_client.upload_image.assert_not_called()

    @pytest.mark.asyncio
    async def test_corrects_filename_to_match_real_type(self, mock_client, tmp_path):
        # A JPEG saved as .png: the server compares Pillow's verdict against the
        # declared MIME type, so the extension has to follow the bytes.
        path = tmp_path / "photo.png"
        path.write_bytes(JPEG_BYTES)

        result = await handle_upload_image(mock_client, {"file_path": str(path)})

        assert not result.isError
        _, sent_name, sent_type = mock_client.upload_image.call_args[0]
        assert sent_type == "image/jpeg"
        assert sent_name.endswith(".jpg")

    @pytest.mark.asyncio
    async def test_base64_requires_filename(self, mock_client):
        result = await handle_upload_image(
            mock_client, {"data_base64": base64.b64encode(PNG_BYTES).decode()}
        )
        assert result.isError
        assert _result_data(result)["error"] == "filename_required"

    @pytest.mark.asyncio
    async def test_invalid_base64(self, mock_client):
        result = await handle_upload_image(
            mock_client, {"data_base64": "!!!not base64!!!", "filename": "x.png"}
        )
        assert result.isError
        assert _result_data(result)["error"] == "invalid_base64"

    @pytest.mark.asyncio
    async def test_surfaces_upload_error(self, mock_client, tmp_path):
        path = tmp_path / "photo.png"
        path.write_bytes(PNG_BYTES)
        mock_client.upload_image.return_value = {"error": "Request was throttled."}

        result = await handle_upload_image(mock_client, {"file_path": str(path)})

        assert result.isError
        assert "throttled" in _result_text(result)

"""The S3 client: SigV4 checked against AWS's published examples, then used against SeaweedFS."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from ringbridge_server.s3 import S3

pytestmark = pytest.mark.anyio

# The example credentials and date from AWS's Signature Version 4 documentation for S3.
AWS = S3(
    endpoint="https://s3.amazonaws.com",
    bucket="examplebucket",
    access_key="AKIAIOSFODNN7EXAMPLE",
    secret_key="wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
    path_style=False,
)
AWS_DATE = datetime(2013, 5, 24, tzinfo=UTC)


def test_presigned_url_matches_the_aws_example() -> None:
    url = AWS.presign_get("test.txt", 86400, now=AWS_DATE)
    assert url == (
        "https://examplebucket.s3.amazonaws.com/test.txt"
        "?X-Amz-Algorithm=AWS4-HMAC-SHA256"
        "&X-Amz-Credential=AKIAIOSFODNN7EXAMPLE%2F20130524%2Fus-east-1%2Fs3%2Faws4_request"
        "&X-Amz-Date=20130524T000000Z&X-Amz-Expires=86400&X-Amz-SignedHeaders=host"
        "&X-Amz-Signature=aeeed9bbccd4d02ee5c0109b86d86835f995330da4c265957d157751f604d404"
    )


@pytest.mark.parametrize(
    ("query", "signature"),
    [
        ("lifecycle", "fea454ca298b7da1c68078a5d1bdbfbbe0d65c699e0f91ac7a200a0136783543"),
        ("max-keys=2&prefix=J", "34b48302e7b5fa45bde8084f4b7868a86f0a534bc59db6670ed5711ef69dc6f7"),
    ],
)
def test_signed_headers_match_the_aws_examples(query: str, signature: str) -> None:
    url = f"https://examplebucket.s3.amazonaws.com/?{query}"
    headers = AWS.signed_headers("GET", url, now=AWS_DATE)
    assert headers["authorization"].endswith(f"Signature={signature}")
    assert "SignedHeaders=host;x-amz-content-sha256;x-amz-date," in headers["authorization"]


def test_urls() -> None:
    s3 = S3("http://localhost:8333/", "rec", "k", "s", public_endpoint="https://files.example.in")
    assert s3.url("recordings/a b.ogg") == "http://localhost:8333/rec/recordings/a%20b.ogg"
    assert s3.url("x.ogg", public=True) == "https://files.example.in/rec/x.ogg"
    assert AWS.url("x.ogg") == "https://examplebucket.s3.amazonaws.com/x.ogg"


@pytest.mark.parametrize("expires", [0, 604_801])
def test_presigned_links_last_at_most_a_week(expires: int) -> None:
    with pytest.raises(ValueError, match="7 days"):
        AWS.presign_get("x", expires)


@pytest.mark.integration
async def test_round_trip_against_the_store(store: S3) -> None:
    key = f"recordings/test/{uuid.uuid4()}.ogg"
    async with httpx.AsyncClient(timeout=10) as http:
        await store.put(http, key, b"OggS fake audio", "audio/ogg")
        assert await store.exists(http, key)

        # Anyone with the link can download until it expires; nobody can after.
        ok = await http.get(store.presign_get(key, 60))
        assert (ok.status_code, ok.content) == (200, b"OggS fake audio")
        an_hour_ago = datetime.now(UTC) - timedelta(hours=1)
        expired = await http.get(store.presign_get(key, 60, now=an_hour_ago))
        assert expired.status_code == 403
        tampered = store.presign_get(key, 60).replace(key, key.replace(".ogg", ".mp3"))
        assert (await http.get(tampered)).status_code == 403

        await store.delete(http, key)
        assert not await store.exists(http, key)
        await store.delete(http, key)  # deleting twice is fine


@pytest.mark.integration
async def test_wrong_credentials_are_refused(store: S3) -> None:
    wrong = S3(store.endpoint, store.bucket, store.access_key, "not-the-secret")
    async with httpx.AsyncClient(timeout=10) as http:
        with pytest.raises(Exception, match="HTTP 403"):
            await wrong.put(http, "recordings/x.ogg", b"x", "audio/ogg")

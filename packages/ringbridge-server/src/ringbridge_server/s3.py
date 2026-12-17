"""The few S3 calls recordings need, signed with AWS Signature Version 4 (#27, ADR-0015).

Presigned downloads, delete, put and bucket creation, against any S3-compatible store: AWS S3,
Cloudflare R2, Backblaze B2, Google Cloud Storage interop, SeaweedFS in the dev stack. Written
here rather than pulling in boto3 for four requests; the signing is checked against AWS's own
published example and exercised against SeaweedFS in the tests.

Path-style URLs (`https://host/bucket/key`) are the default because most S3-compatible stores
want them; set `path_style=False` for virtual-hosted ones (`https://bucket.host/key`).
"""

from __future__ import annotations

import hashlib
import hmac
from dataclasses import dataclass, field
from datetime import UTC, datetime
from urllib.parse import quote, urlsplit

import httpx

ALGORITHM = "AWS4-HMAC-SHA256"
UNSIGNED = "UNSIGNED-PAYLOAD"
EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()


class S3Error(Exception):
    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class S3:
    endpoint: str  # e.g. http://localhost:8333 or https://s3.ap-south-1.amazonaws.com
    bucket: str
    access_key: str
    secret_key: str = field(repr=False)
    region: str = "us-east-1"
    path_style: bool = True
    public_endpoint: str | None = None  # what download links use, if users reach it elsewhere

    # ------------------------------------------------------------------ URLs and signing

    def url(self, key: str, *, public: bool = False) -> str:
        base = self.public_endpoint if public and self.public_endpoint else self.endpoint
        base = base.rstrip("/")
        path = _quote_path(key)
        if self.path_style:
            return f"{base}/{self.bucket}/{path}" if key else f"{base}/{self.bucket}"
        scheme, host = base.split("://", 1)
        return f"{scheme}://{self.bucket}.{host}/{path}"

    def presign_get(self, key: str, expires_s: int, *, now: datetime | None = None) -> str:
        """A link anyone can download `key` with until it expires (at most 7 days)."""
        if not 1 <= expires_s <= 604_800:
            raise ValueError("presigned links last from 1 second to 7 days")
        url = self.url(key, public=True)
        at = (now or datetime.now(UTC)).astimezone(UTC)
        amz_date, scope = _amz_date(at), self._scope(at)
        query = {
            "X-Amz-Algorithm": ALGORITHM,
            "X-Amz-Credential": f"{self.access_key}/{scope}",
            "X-Amz-Date": amz_date,
            "X-Amz-Expires": str(expires_s),
            "X-Amz-SignedHeaders": "host",
        }
        parts = urlsplit(url)
        canonical_query = _canonical_query(query)
        canonical = "\n".join(
            ["GET", parts.path or "/", canonical_query, f"host:{parts.netloc}\n", "host", UNSIGNED]
        )
        signature = self._sign(canonical, amz_date, at)
        return f"{url}?{canonical_query}&X-Amz-Signature={signature}"

    def signed_headers(
        self, method: str, url: str, body: bytes = b"", *, now: datetime | None = None
    ) -> dict[str, str]:
        at = (now or datetime.now(UTC)).astimezone(UTC)
        amz_date = _amz_date(at)
        parts = urlsplit(url)
        payload = hashlib.sha256(body).hexdigest()
        headers = {"host": parts.netloc, "x-amz-content-sha256": payload, "x-amz-date": amz_date}
        names = sorted(headers)
        canonical = "\n".join(
            [
                method,
                parts.path or "/",
                _canonical_query(dict(_pairs(parts.query))),
                "".join(f"{n}:{headers[n]}\n" for n in names),
                ";".join(names),
                payload,
            ]
        )
        signature = self._sign(canonical, amz_date, at)
        credential = f"{self.access_key}/{self._scope(at)}"
        headers["authorization"] = (
            f"{ALGORITHM} Credential={credential}, SignedHeaders={';'.join(names)}, "
            f"Signature={signature}"
        )
        del headers["host"]  # httpx sets it from the URL
        return headers

    def _scope(self, at: datetime) -> str:
        return f"{at:%Y%m%d}/{self.region}/s3/aws4_request"

    def _sign(self, canonical_request: str, amz_date: str, at: datetime) -> str:
        to_sign = "\n".join(
            [
                ALGORITHM,
                amz_date,
                self._scope(at),
                hashlib.sha256(canonical_request.encode()).hexdigest(),
            ]
        )
        key = f"AWS4{self.secret_key}".encode()
        for part in (f"{at:%Y%m%d}", self.region, "s3", "aws4_request"):
            key = hmac.new(key, part.encode(), hashlib.sha256).digest()
        return hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()

    # ------------------------------------------------------------------ requests

    async def _request(
        self, http: httpx.AsyncClient, method: str, key: str, body: bytes = b"", **headers: str
    ) -> httpx.Response:
        url = self.url(key)
        signed = self.signed_headers(method, url, body) | headers
        try:
            return await http.request(method, url, content=body or None, headers=signed)
        except httpx.HTTPError as e:
            raise S3Error(f"S3 unreachable: {type(e).__name__}") from e

    async def delete(self, http: httpx.AsyncClient, key: str) -> None:
        """Delete `key`. Deleting a key that isn't there succeeds, as S3 defines it."""
        r = await self._request(http, "DELETE", key)
        if r.status_code not in (200, 204, 404):
            raise S3Error(
                f"delete {key}: HTTP {r.status_code} {r.text[:200]}", status=r.status_code
            )

    async def put(self, http: httpx.AsyncClient, key: str, body: bytes, content_type: str) -> None:
        r = await self._request(http, "PUT", key, body, **{"content-type": content_type})
        if r.status_code != 200:
            raise S3Error(f"put {key}: HTTP {r.status_code} {r.text[:200]}", status=r.status_code)

    async def exists(self, http: httpx.AsyncClient, key: str) -> bool:
        r = await self._request(http, "HEAD", key)
        if r.status_code in (200, 404):
            return r.status_code == 200
        raise S3Error(f"head {key}: HTTP {r.status_code}", status=r.status_code)

    async def ensure_bucket(self, http: httpx.AsyncClient) -> None:
        r = await self._request(http, "PUT", "")
        if r.status_code == 200 or "BucketAlready" in r.text:
            return
        raise S3Error(f"create bucket {self.bucket}: HTTP {r.status_code} {r.text[:200]}")


def _amz_date(at: datetime) -> str:
    return f"{at:%Y%m%dT%H%M%SZ}"


def _quote_path(key: str) -> str:
    return quote(key, safe="/-_.~")


def _canonical_query(query: dict[str, str]) -> str:
    return "&".join(
        f"{quote(k, safe='-_.~')}={quote(v, safe='-_.~')}" for k, v in sorted(query.items())
    )


def _pairs(query: str) -> list[tuple[str, str]]:
    return [tuple(p.split("=", 1)) if "=" in p else (p, "") for p in query.split("&") if p]  # type: ignore[misc]

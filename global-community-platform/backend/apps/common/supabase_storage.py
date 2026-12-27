"""Django storage backend for Supabase Storage (its REST API).

Used when the Supabase integration provides SUPABASE_URL and
SUPABASE_SERVICE_ROLE_KEY (e.g. the Vercel Marketplace integration), so no
separate S3 access keys are needed. Files live in one private bucket; browsers
get short-lived signed URLs (which support HTTP Range, so videos can seek).
"""
import json
import urllib.error
import urllib.parse
import urllib.request

from django.conf import settings
from django.core.files.base import ContentFile
from django.core.files.storage import Storage
from django.utils.deconstruct import deconstructible


class SupabaseStorageError(Exception):
    pass


@deconstructible
class SupabaseStorage(Storage):
    def __init__(self, url=None, key=None, bucket=None, expires=None, timeout=60):
        self.base = (url or settings.SUPABASE_URL).rstrip("/") + "/storage/v1"
        self.key = key or settings.SUPABASE_STORAGE_KEY
        self.bucket = bucket or settings.SUPABASE_STORAGE_BUCKET
        self.expires = int(expires or settings.SUPABASE_URL_EXPIRE)
        self.timeout = timeout

    # ------------------------------------------------------------ HTTP
    def _path(self, name):
        return urllib.parse.quote(name.lstrip("/"), safe="/")

    def _request(self, method, path, body=None, headers=None):
        """Return (status, headers, body bytes). 4xx/5xx raise unless 404/400 on reads."""
        request = urllib.request.Request(self.base + path, data=body, method=method)
        request.add_header("apikey", self.key)
        # New Supabase API keys are not JWTs; send them only as apikey.
        if not self.key.startswith(("sb_secret_", "sb_publishable_")):
            request.add_header("Authorization", f"Bearer {self.key}")
        for header, value in (headers or {}).items():
            request.add_header(header, value)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                return response.status, dict(response.headers), response.read()
        except urllib.error.HTTPError as error:
            return error.code, dict(error.headers or {}), error.read()

    def _ensure(self, status, body, action, name):
        if status >= 300:
            raise SupabaseStorageError(f"{action} {name!r} failed: HTTP {status} {body[:200]!r}")

    # ------------------------------------------------------------ Storage API
    def _save(self, name, content):
        if hasattr(content, "seek"):
            content.seek(0)
        data = content.read()
        if isinstance(data, str):
            data = data.encode()
        content_type = getattr(content, "content_type", None) or "application/octet-stream"
        status, _, body = self._request(
            "POST", f"/object/{self.bucket}/{self._path(name)}", data,
            {"Content-Type": content_type, "x-upsert": "false", "Cache-Control": "max-age=31536000"},
        )
        self._ensure(status, body, "Upload", name)
        return name

    def _open(self, name, mode="rb"):
        status, _, body = self._request("GET", f"/object/{self.bucket}/{self._path(name)}")
        if status == 404 or status == 400:
            raise FileNotFoundError(name)
        self._ensure(status, body, "Download", name)
        return ContentFile(body, name=name)

    def delete(self, name):
        if not name:
            return
        status, _, body = self._request(
            "DELETE", f"/object/{self.bucket}", json.dumps({"prefixes": [name]}).encode(),
            {"Content-Type": "application/json"},
        )
        if status not in (200, 204, 404):
            self._ensure(status, body, "Delete", name)

    def _info(self, name):
        status, headers, body = self._request("GET", f"/object/info/{self.bucket}/{self._path(name)}")
        if status in (400, 404):
            return None
        self._ensure(status, body, "Info", name)
        try:
            return json.loads(body or b"{}")
        except ValueError:
            return {}

    def exists(self, name):
        return self._info(name) is not None

    def size(self, name):
        info = self._info(name)
        if info is None:
            raise FileNotFoundError(name)
        metadata = info.get("metadata") or {}
        return int(info.get("size") or metadata.get("size") or metadata.get("contentLength") or 0)

    def url(self, name):
        status, _, body = self._request(
            "POST", f"/object/sign/{self.bucket}/{self._path(name)}",
            json.dumps({"expiresIn": self.expires}).encode(), {"Content-Type": "application/json"},
        )
        self._ensure(status, body, "Sign", name)
        signed = json.loads(body).get("signedURL") or json.loads(body).get("signedUrl")
        return self.base + signed if signed.startswith("/") else signed

    # ------------------------------------------------------------ direct uploads
    def create_upload_url(self, name):
        """One-time URL the browser can PUT a file to (no API key in the browser)."""
        status, _, body = self._request("POST", f"/object/upload/sign/{self.bucket}/{self._path(name)}", b"{}", {"Content-Type": "application/json"})
        self._ensure(status, body, "Sign upload", name)
        data = json.loads(body)
        url = data.get("url") or data.get("signedURL") or ""
        if url.startswith("/"):
            url = self.base + url
        if "token=" not in url and data.get("token"):
            url += ("&" if "?" in url else "?") + f"token={data['token']}"
        return url

    def move(self, source, destination):
        status, _, body = self._request(
            "POST", "/object/move",
            json.dumps({"bucketId": self.bucket, "sourceKey": source, "destinationKey": destination}).encode(),
            {"Content-Type": "application/json"},
        )
        self._ensure(status, body, "Move", source)
        return destination

    def read_head(self, name, length=64):
        """The first bytes of a stored file (to check its real type) without downloading it all."""
        status, _, body = self._request("GET", f"/object/{self.bucket}/{self._path(name)}", headers={"Range": f"bytes=0-{length - 1}"})
        if status in (400, 404):
            raise FileNotFoundError(name)
        self._ensure(status, body, "Read", name)
        return body[:length]

    def check(self):
        """Cheap health probe: can we see the bucket?"""
        status, _, _ = self._request("GET", f"/bucket/{self.bucket}")
        return status == 200

    # ------------------------------------------------------------ housekeeping
    def list_folder(self, prefix="", offset=0, limit=1000):
        status, _, body = self._request(
            "POST", f"/object/list/{self.bucket}",
            json.dumps({"prefix": prefix, "limit": limit, "offset": offset, "sortBy": {"column": "name", "order": "asc"}}).encode(),
            {"Content-Type": "application/json"},
        )
        self._ensure(status, body, "List", prefix or "/")
        return json.loads(body or b"[]")

    def walk(self, prefix="", max_objects=50_000):
        """Yield (name, size, updated_at) for every object under prefix (folders recursed)."""
        seen = 0
        stack = [prefix.strip("/")]
        while stack:
            folder = stack.pop()
            offset = 0
            while True:
                entries = self.list_folder(folder, offset=offset)
                for entry in entries:
                    path = f"{folder}/{entry['name']}" if folder else entry["name"]
                    if entry.get("id") is None:  # a folder
                        stack.append(path)
                        continue
                    metadata = entry.get("metadata") or {}
                    seen += 1
                    yield path, int(metadata.get("size") or 0), entry.get("updated_at") or entry.get("created_at") or ""
                    if seen >= max_objects:
                        return
                if len(entries) < 1000:
                    break
                offset += len(entries)

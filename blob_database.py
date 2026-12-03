import json
import re
import uuid
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

PATHNAME = 'quadtally-demo.sqlite'
MAX_SNAPSHOT_BYTES = 4 * 1024 * 1024


class BlobUnavailable(Exception):
    pass


class SnapshotConflict(Exception):
    pass


class BlobDatabase:
    """Persist a small, isolated demo database using Vercel Blob ETags."""

    def __init__(self, token):
        store = re.fullmatch(r'vercel_blob_rw_([A-Za-z0-9]+)_.+', token)
        if not store:
            raise BlobUnavailable('The database storage credential is invalid.')
        self.store_id = store[1]
        self.authorization = f'Bearer {token}'

    def load(self, connection):
        request = Request(
            f'https://{self.store_id}.private.blob.vercel-storage.com/{PATHNAME}?cache=0',
            headers={'Authorization': self.authorization},
        )
        try:
            with urlopen(request, timeout=8) as response:
                etag = response.headers.get('ETag')
                data = response.read(MAX_SNAPSHOT_BYTES + 1)
        except HTTPError as error:
            if error.code == 404:
                return None
            raise BlobUnavailable(f'Database read failed (HTTP {error.code}).') from None
        except (URLError, TimeoutError):
            raise BlobUnavailable('The database store did not respond.') from None
        if not etag or len(data) > MAX_SNAPSHOT_BYTES:
            raise BlobUnavailable('The database snapshot exceeds the demo limit or has no version.')
        connection.deserialize(data)
        return etag

    def save(self, connection, etag):
        data = connection.serialize()
        if len(data) > MAX_SNAPSHOT_BYTES:
            raise BlobUnavailable('The demo database has reached its size limit.')
        headers = {
            'Authorization': self.authorization,
            'X-API-Version': '13',
            'X-API-Blob-Request-Id': f'{self.store_id}:{uuid.uuid4()}',
            'X-API-Blob-Request-Attempt': '0',
            'X-Vercel-Blob-Store-Id': self.store_id,
            'X-Vercel-Blob-Access': 'private',
            'X-Add-Random-Suffix': '0',
            'X-Allow-Overwrite': '1' if etag else '0',
            'X-Content-Type': 'application/octet-stream',
            'Content-Type': 'application/octet-stream',
        }
        if etag:
            headers['X-If-Match'] = etag
        request = Request(
            f'https://vercel.com/api/blob/?pathname={PATHNAME}', data=data,
            headers=headers, method='PUT',
        )
        try:
            with urlopen(request, timeout=10) as response:
                next_etag = json.load(response).get('etag')
        except HTTPError as error:
            if error.code in (409, 412):
                raise SnapshotConflict from None
            if error.code == 400:
                try:
                    code = json.load(error).get('error', {}).get('code')
                except (ValueError, AttributeError):
                    code = None
                if code in {'blob_already_exists', 'precondition_failed'}:
                    raise SnapshotConflict from None
            raise BlobUnavailable(f'Database write failed (HTTP {error.code}).') from None
        except (URLError, TimeoutError, ValueError):
            raise BlobUnavailable('The database write could not be confirmed.') from None
        if not next_etag:
            raise BlobUnavailable('The database write returned no version.')
        return next_etag

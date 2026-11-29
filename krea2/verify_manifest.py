"""Check the pinned Hugging Face file metadata without downloading weights."""
from http.client import HTTPSConnection, HTTPException
import json
from pathlib import Path
import time
from urllib.parse import urljoin, urlsplit


def source_metadata(url):
    for _ in range(4):
        location = urlsplit(url)
        if location.scheme != 'https' or location.netloc != 'huggingface.co':
            raise ValueError('Expected a Hugging Face source URL.')

        connection = HTTPSConnection(location.hostname, timeout=15)
        try:
            connection.request('HEAD', location.path)
            response = connection.getresponse()
            etag = response.getheader('X-Linked-Etag')
            size = response.getheader('X-Linked-Size')
            if response.status in (200, 302, 307) and etag and size:
                return response.getheader('X-Repo-Commit'), int(size), etag.strip('"')
            redirect = response.getheader('Location')
            if response.status not in (301, 302, 307, 308) or not redirect:
                raise OSError(f'Hugging Face returned HTTP {response.status} without file metadata.')
            url = urljoin(url, redirect)
        finally:
            connection.close()
    raise OSError('Hugging Face returned too many redirects.')


def verify(model):
    _, _, revision_and_file = model['url'].partition('/resolve/')
    revision, _, _ = revision_and_file.partition('/')
    for attempt in range(3):
        try:
            actual = source_metadata(model['url'])
            break
        except (OSError, HTTPException):
            if attempt == 2:
                raise
            time.sleep(2 ** attempt)

    expected = revision, model['bytes'], model['sha256']
    if actual != expected:
        raise ValueError(f'Expected revision, bytes and SHA-256 {expected}, source reports {actual}.')


if __name__ == '__main__':
    models = json.loads(Path(__file__).with_name('setup.lock.json').read_text())['models']
    for model in models:
        try:
            verify(model)
        except (ValueError, OSError, HTTPException) as exc:
            raise SystemExit(f'{model["path"]}: {exc}') from exc
        print(f'OK {model["path"]}')

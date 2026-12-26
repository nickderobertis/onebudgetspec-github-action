#!/usr/bin/env python3
"""Install the published core CLI wheel: one exact version, checked against its index hash.

Usage: install_core.py VERSION DIRECTORY. A wheel is a zip, and this one holds one executable,
so a cold job needs neither pip nor a virtual environment. PIP_INDEX_URL names another index,
as it does for pip. A request that met a passing failure is repeated, each time saying so in one
line on stdout. Otherwise quiet on success; a failure names what went wrong on stderr and exits 1.
"""
import email.utils
import hashlib
import html.parser
import http.client
import io
import os
from pathlib import Path
import platform
import socket
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile

PROJECT = 'onebudgetspec-cli'
ATTEMPT_SECONDS = 30
# The wait before each further attempt at one request, unless the index asks for a longer one.
WAITS = (2, 8)
# What the waits of one request may add up to, whatever `Retry-After` says.
WAITING_SECONDS = 30
# `socket.timeout` is its own class before Python 3.10, and TLS reports a dropped connection as its own errors.
PASSING_ERRORS = (ConnectionError, TimeoutError, socket.timeout, socket.gaierror, http.client.IncompleteRead,
                  ssl.SSLEOFError, ssl.SSLZeroReturnError)


class Links(html.parser.HTMLParser):
    """The file links of one PEP 503 simple page."""

    def __init__(self):
        super().__init__()
        self.links = []

    def handle_starttag(self, tag, attrs):
        if tag == 'a':
            self.links.extend(value for name, value in attrs if name == 'href' and value)


def platform_tag():
    """The wheel platform tag core publishes for this runner, or a refusal naming it."""
    machine = platform.machine().lower()
    tags = {
        ('linux', 'x86_64'): 'manylinux_2_39_x86_64',
        ('linux', 'aarch64'): 'manylinux_2_39_aarch64',
        ('darwin', 'arm64'): 'macosx_11_0_arm64',
    }
    tag = tags.get((sys.platform, machine))
    if tag is None:
        raise ValueError(f'core publishes no wheel for {sys.platform} {machine}; use a Linux or Apple Silicon runner')
    return tag


def attempt(url):
    """One request's answer, given up after ATTEMPT_SECONDS in all.

    A socket's own timeout starts again with every byte and does not cover the name lookup, so the
    request runs in a thread that is left behind when its time is up.
    """
    outcome = {}

    def request():
        try:
            asked = urllib.request.Request(url, headers={'User-Agent': 'onebudgetspec-github-action'})
            with urllib.request.urlopen(asked, timeout=ATTEMPT_SECONDS) as response:
                outcome['answer'] = response.read()
        except urllib.error.HTTPError as error:
            error.close()
            outcome['error'] = error
        except Exception as error:  # Raised again below, in the caller's thread.
            outcome['error'] = error

    worker = threading.Thread(target=request, daemon=True)
    worker.start()
    worker.join(ATTEMPT_SECONDS)
    if 'error' in outcome:
        raise outcome['error']
    if 'answer' not in outcome:
        raise TimeoutError(f'no complete answer in {ATTEMPT_SECONDS} seconds')
    return outcome['answer']


def passes_by_itself(error):
    """Whether the same request may well succeed a moment later."""
    if isinstance(error, urllib.error.HTTPError):
        return error.code in (408, 429) or 500 <= error.code < 600
    if isinstance(error, urllib.error.URLError):
        error = error.reason
    return isinstance(error, PASSING_ERRORS)


def retry_after(error):
    """The seconds an HTTP refusal's `Retry-After` asks for, as a count or a date; 0 without a valid one."""
    value = (error.headers.get('Retry-After') or '').strip() if isinstance(error, urllib.error.HTTPError) else ''
    if value.isascii() and value.isdigit():
        return float(value)
    try:
        return max(0.0, email.utils.parsedate_to_datetime(value).timestamp() - time.time())
    except (TypeError, ValueError, OverflowError):
        return 0.0


def fetch(url):
    """Read one URL, repeating a request whose failure passes by itself and naming the URL when it lasts."""
    left = WAITING_SECONDS
    for wait in (*WAITS, None):
        try:
            return attempt(url)
        except (OSError, http.client.IncompleteRead) as error:
            if not passes_by_itself(error):
                raise
            asked = retry_after(error)
            if wait is None or asked > left:
                raise OSError(f'{url}: {error}') from error
            wait = min(max(wait, asked), left)
            print(f'install_core: {url}: {error}; asking again in {wait:.0f} seconds', flush=True)
        time.sleep(wait)
        left -= wait
    raise AssertionError('unreachable: the last attempt returns or raises')


def wheel_url(index, version):
    """The exact wheel's URL and its index-declared sha256."""
    page_url = f'{index.rstrip("/")}/{PROJECT}/'
    parser = Links()
    parser.feed(fetch(page_url).decode())
    name = f'onebudgetspec_cli-{version}-py3-none-{platform_tag()}.whl'
    for link in parser.links:
        address, _, fragment = link.partition('#')
        if address.rsplit('/', 1)[-1] == name:
            digest = dict(urllib.parse.parse_qsl(fragment)).get('sha256')
            if not digest:
                raise ValueError(f'the index lists {name} without a sha256')
            return urllib.parse.urljoin(page_url, address), digest
    raise ValueError(f'the index at {page_url} has no {name}; wait for that release or fix the pin')


def main():
    if len(sys.argv) != 3:
        raise ValueError('usage: install_core.py VERSION DIRECTORY')
    version, directory = sys.argv[1], Path(sys.argv[2])
    index = os.environ.get('PIP_INDEX_URL', 'https://pypi.org/simple')
    url, digest = wheel_url(index, version)
    wheel = fetch(url)
    if hashlib.sha256(wheel).hexdigest() != digest:
        raise ValueError(f'{url} does not match its index sha256; retry, or report the release')
    member = f'onebudgetspec_cli-{version}.data/scripts/onebudgetspec'
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / 'onebudgetspec'
    target.write_bytes(zipfile.ZipFile(io.BytesIO(wheel)).read(member))
    target.chmod(0o755)


if __name__ == '__main__':
    try:
        main()
    except (ValueError, OSError, KeyError, zipfile.BadZipFile) as error:
        print(f'install_core: {error}', file=sys.stderr)
        sys.exit(1)

"""HTTP compression and revalidation for public assets only."""

import gzip
import json
import re
import time
from functools import lru_cache
from pathlib import Path

from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import HTMLResponse
from starlette.middleware.gzip import GZipMiddleware
from starlette.staticfiles import StaticFiles


def _accepts_gzip(headers):
    """Starlette's substring check alone would accept gzip;q=0."""
    qualities = {}
    for value in headers.getlist("accept-encoding"):
        for entry in value.lower().split(","):
            coding, _, params = entry.strip().partition(";")
            weight = params.partition("=")[2] if params else "1"
            try:
                qualities[coding.strip()] = float(weight)
            except ValueError:
                qualities[coding.strip()] = 0
    quality = qualities.get("gzip", qualities.get("*", 0))
    return 0 < quality <= 1 and quality >= qualities.get("identity", 0)


class StaticAssets:
    def __init__(self, directory):
        self.files = StaticFiles(directory=directory)
        self.compressed = GZipMiddleware(self.files, minimum_size=1024, compresslevel=4)

    async def __call__(self, scope, receive, send):
        headers = Headers(scope=scope)
        handler = self.files
        # Byte ranges refer to the original file, not compressed stream offsets.
        if scope["method"] == "GET" and "range" not in headers and _accepts_gzip(headers):
            scope = dict(scope)
            MutableHeaders(scope=scope)["accept-encoding"] = "gzip"
            handler = self.compressed

        async def send_asset(message):
            if message["type"] == "http.response.start":
                response = MutableHeaders(scope=message)
                response["cache-control"] = "no-cache"
                response["vary"] = "Accept-Encoding"
                # The same weak validator describes equivalent content across
                # encodings. StaticFiles handles If-None-Match before this step.
                if "etag" in response:
                    response["etag"] = "W/" + response["etag"].removeprefix("W/")
            await send(message)

        await handler(scope, receive, send_asset)


@lru_cache(maxsize=1)
def _home_shell():
    """Build once per process from the same ordered asset list as static/index.html."""
    static = Path("static")
    html = (static / "index.html").read_text(encoding="utf-8")
    scripts = []

    def inline_style(match):
        css = (static / match[1]).read_text(encoding="utf-8")
        return f"<style>{css}</style>"

    def defer_script(match):
        # Inline classic scripts do not support defer. Run at the end of the
        # document in the original order, retaining separate script tags.
        js = (static / match[1]).read_text(encoding="utf-8")
        scripts.append(f"<script>{js}</script>")
        return ""

    html = re.sub(r'<link rel="stylesheet" href="/static/([\w.-]+\.css)\?v=[\w.-]+">', inline_style, html)
    html = re.sub(r'<script defer src="/static/([\w.-]+\.js)\?v=[\w.-]+"></script>', defer_script, html)
    return html.replace("</body>", "\n".join(scripts) + "\n</body>")


@lru_cache(maxsize=4)
def _home_bytes(snapshot, compressed, copied_at=None):
    # Only public data goes into this shared response. Escape the HTML raw-text
    # terminator even though the JSON block is inert and never evaluated as JS.
    stamp = f' data-copied-at="{copied_at}"' if copied_at else ""
    markup = f'<script type="application/json"{stamp} id="initial-macro">' + snapshot.replace("<", r"\u003c") + "</script>"
    body = _home_shell().replace("</body>", markup + "\n</body>").encode("utf-8")
    return gzip.compress(body, compresslevel=5, mtime=0) if compressed else body


def _snapshot_json(data):
    return json.dumps(data, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def warm_home(data):
    """Build the common gzip variant before the first public request."""
    _home_bytes(_snapshot_json(data), True)


def board_copy_response(headers, board):
    """No session, account or request data is included in the public document."""
    fields = ("price", "change", "pct_change", "previous_close", "history", "as_of",
              "source", "session", "available", "fallback", "refreshing", "stale")
    public = {name: {key: row[key] for key in fields if key in row} for name, row in board.items()}
    compressed = _accepts_gzip(headers)
    # Minute precision agrees with the UI and shares compression across visitors.
    stamp = int(time.time() // 60) * 60
    body = _home_bytes(_snapshot_json(public), compressed, stamp)
    return HTMLResponse(body, headers={
        "Cache-Control": "public, max-age=0",
        "Vary": "Accept-Encoding, X-Board-Copy, Cookie, Authorization",
        "X-Board-Copy": "1",
        "X-Board-Time": str(stamp),
        "X-Robots-Tag": "noindex",
        **({"Content-Encoding": "gzip"} if compressed else {}),
    })


def home_response(headers, data):
    compressed = _accepts_gzip(headers)
    snapshot = _snapshot_json(data)
    return HTMLResponse(_home_bytes(snapshot, compressed), headers={
        "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
        "Pragma": "no-cache",
        "Expires": "0",
        "Vary": "Accept-Encoding",
        **({"Content-Encoding": "gzip"} if compressed else {}),
    })

"""HTTP server entrypoint for audit trail service."""
from __future__ import annotations

import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from audit_trail.router import AuditRouter
from audit_trail.store import create_default_store


DEFAULT_PORT = 8805


def _make_handler(router: AuditRouter):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            router.handle(self)

        def do_POST(self) -> None:  # noqa: N802
            router.handle(self)

        def do_PUT(self) -> None:  # noqa: N802
            router.handle(self)

        def do_DELETE(self) -> None:  # noqa: N802
            router.handle(self)

        def log_message(self, format: str, *args) -> None:  # noqa: A002
            return

    return Handler


def main() -> None:
    port = int(os.environ.get("PORT", DEFAULT_PORT))
    store = create_default_store()
    router = AuditRouter(store)
    server = ThreadingHTTPServer(("0.0.0.0", port), _make_handler(router))
    print(f"audit-trail-py listening on {port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.server_close()


if __name__ == "__main__":
    main()

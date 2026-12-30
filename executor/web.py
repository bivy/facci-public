#!/usr/bin/env python3
"""The executor's page and its data, on this Mac only (docs/spec.md, Page and data). Stdlib only, Python 3.9 import-safe.

`web.py` serves http://127.0.0.1:8791. `web.py --sample [paused|low-disk|stopped|empty]` serves docs/sample/ instead, to look
at the page with no executor.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, urlsplit

import data

HERE = Path(__file__).resolve().parent
PAGE, SAMPLES = HERE / "page", HERE / "docs" / "sample"
PORT = 8791
THIS_MAC = ("127.0.0.1", "localhost")
MAX_BODY = 16384
JOB_WRITES = {"cancel": "cancel", "free": "free", "raise": "put_first", "lower": "put_back"}  # the address's last word: the call
KINDS = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8"}


class Samples:
    """docs/sample/ behind the same calls as data.Data; it takes no change."""

    def __init__(self, name: str = "") -> None:
        self.name = "state-%s" % name if name else "state"

    def _read(self, name: str) -> Dict[str, Any]:
        return json.loads((SAMPLES / ("%s.json" % name)).read_text())

    def state(self) -> Dict[str, Any]:
        return self._read(self.name)

    def job(self, number: int) -> Optional[Dict[str, Any]]:
        """The sample job; another job of the lists is its row over the sample's details."""
        state = self.state()
        row = next((row for name in ("running", "queued", "recent") for row in state[name] if row["id"] == number), None)
        if row is None:
            return None
        ended = row["finished_at"] is not None
        return dict(self._read("job"), at=state["at"], **row, can={
            "cancel": not ended, "free": ended, "raise": row["state"] == "queued" and not row["raised"], "lower": row["state"] == "queued" and bool(row["raised"])})

    def log(self, number: int, start: int) -> Dict[str, Any]:
        text = "> Task :app:compileDebugKotlin\n> Task :app:mergeDebugResources\n"
        return {"text": text if start <= 0 else "", "next": len(text), "ended": number not in (812, 815)}

    def load(self) -> Dict[str, Any]:
        return dict(self._read("load"), **self._no("points"))

    def types(self) -> Dict[str, Any]:
        return dict(self._read("types"), **self._no("types"))

    def disk_use(self) -> Dict[str, Any]:
        found = self._read("disk")
        if self.name == "state-empty":
            found.update(held_bytes=0, totals=[dict(row, count=0, bytes=0) for row in found["totals"]],
                         places=dict(found["places"], rows=[]), **self._no("largest", "unwatched_types"))
        return found

    def settings(self) -> Dict[str, Any]:
        found = self._read("settings")
        found["admission"].update(self._no("classes", "days"))
        return dict(found, guards=self.state()["guards"], **self._no("schedule"))

    def _no(self, *names: str) -> Dict[str, list]:
        """These lists as they are before any job ran, in the empty state only."""
        return {name: [] for name in names} if self.name == "state-empty" else {}

    def _refuse(self, *_: Any) -> None:
        raise ValueError("this page shows sample data, so nothing changes")

    pause = cancel = free = put_first = put_back = change_settings = _refuse


class Handler(BaseHTTPRequestHandler):
    source: Any  # data.Data or Samples
    page: Path

    def _send(self, code: int, kind: str, body: bytes) -> None:
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", "frame-ancestors 'self'")  # no other site shows the page and borrows a click
        self.end_headers()
        self.wfile.write(body)

    def _answer(self, code: int, found: Any) -> None:
        self._send(code, "application/json", json.dumps(found).encode())

    def _own_host(self) -> bool:
        """Another site's name that points at 127.0.0.1 is that site, not this page."""
        return (self.headers.get("Host") or "").rsplit(":", 1)[0].lower() in THIS_MAC

    def _read(self, path: str, query: str) -> Any:
        """The answer of a data address; None when there is no such address or job."""
        plain = {"/api/state": self.source.state, "/api/load": self.source.load, "/api/types": self.source.types,
                 "/api/disk": self.source.disk_use, "/api/settings": self.source.settings}
        if path in plain:
            return plain[path]()
        asked = re.fullmatch(r"/api/jobs/(\d{1,12})(/log)?", path)
        if asked is None:
            return None
        if not asked[2]:
            return self.source.job(int(asked[1]))
        start = parse_qs(query).get("from", ["0"])[0]
        return self.source.log(int(asked[1]), int(start) if re.fullmatch(r"-?\d{1,15}", start) else 0)

    def do_GET(self) -> None:
        if not self._own_host():
            return self._answer(403, {"error": "this page is for this Mac only"})
        url = urlsplit(self.path)
        file = re.fullmatch(r"/page/([a-z]+\.(?:js|html))", url.path)
        name = "index.html" if url.path == "/" else file[1] if file else None
        if name is not None and (self.page / name).is_file():
            return self._send(200, KINDS[Path(name).suffix], (self.page / name).read_bytes())
        try:
            found = self._read(url.path, url.query)
        except Exception as exc:  # noqa: BLE001 - one failed read is said on the page, and the server goes on
            return self._answer(500, {"error": "%s: %s" % (type(exc).__name__, exc)})
        self._answer(200, found) if found is not None else self._answer(404, {"error": "nothing here"})

    def _refusal(self) -> Optional[str]:
        """Why a write is not taken, or None. A page of another site cannot send JSON here without asking first, and this
        server never answers that question."""
        origin = self.headers.get("Origin")
        if not self._own_host() or (origin is not None and origin != "http://%s" % self.headers.get("Host")):
            return "changes are taken only from this page, on this Mac"
        if (self.headers.get("Content-Type") or "").split(";")[0].strip() != "application/json":
            return "send application/json"
        return None

    def do_POST(self) -> None:
        refused = self._refusal()
        if refused:
            return self._answer(400, {"error": refused})
        path = urlsplit(self.path).path
        asked = re.fullmatch(r"/api/jobs/(\d{1,12})/(%s)" % "|".join(JOB_WRITES), path)
        whole = {"/api/pause": self.source.pause, "/api/settings": self.source.change_settings}.get(path)
        if asked is None and whole is None:
            return self._answer(404, {"error": "nothing here"})
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if not 0 < length <= MAX_BODY:
                raise ValueError("send a JSON body of at most %d bytes" % MAX_BODY)
            change = json.loads(self.rfile.read(length))
            if asked is not None:
                getattr(self.source, JOB_WRITES[asked[2]])(int(asked[1]))
            else:
                whole(change)  # type: ignore[misc]
        except ValueError as exc:
            return self._answer(400, {"error": str(exc)})
        except Exception as exc:  # noqa: BLE001 - said on the page; the server goes on
            return self._answer(500, {"error": "%s: %s" % (type(exc).__name__, exc)})
        self._answer(200, {"ok": True})

    def log_message(self, format: str, *args: Any) -> None:
        pass


def server(source: Any, port: int = PORT, page: Path = PAGE) -> ThreadingHTTPServer:
    """The server of `source`'s answers and the files of `page`, bound to this Mac; port 0 takes a free one."""
    return ThreadingHTTPServer(("127.0.0.1", port), type("Served", (Handler,), {"source": source, "page": page}))


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="the executor's page, on this Mac only")
    parser.add_argument("--port", type=int, default=PORT)
    parser.add_argument("--store", help="another data folder than this Mac's executor's")
    parser.add_argument("--sample", nargs="?", const="", choices=("", "paused", "low-disk", "stopped", "empty"),
                        help="serve docs/sample/, in this state")
    args = parser.parse_args(argv)
    served = server(Samples(args.sample) if args.sample is not None else data.Data(args.store or os.environ.get("FACCI_JOB_STORE")), args.port)
    print("the executor's page: http://127.0.0.1:%d" % served.server_port, flush=True)
    try:
        served.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())

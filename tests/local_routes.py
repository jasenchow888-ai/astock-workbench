"""Three isolated HTTP listeners. The proxy doubles only return canned bodies."""

import json, os, socket, threading, sys
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch
from backend import net


class Fixture(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.calls += 1
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps(dict(port=self.server.server_port)).encode())

    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        self.do_GET()

    def log_message(self, *args):
        pass


def guard(event, args):
    if event == "socket.connect" and args[1][0] != "127.0.0.1":
        raise RuntimeError("loopback only")


if __name__ == "__main__":
    sys.addaudithook(guard)
    real = socket.getaddrinfo

    def lookup(host, *a, **kw):
        if host not in ("fixture.invalid", "localhost", "127.0.0.1"):
            raise ValueError("local names only")
        return real("127.0.0.1", *a, **kw)

    with ExitStack() as stack:
        stack.enter_context(patch("socket.getaddrinfo", side_effect=lookup))
        stack.enter_context(patch.dict(os.environ, {}, clear=True))
        ports = []
        for _ in range(3):
            service = ThreadingHTTPServer(("127.0.0.1", 0), Fixture)
            service.calls = 0
            threading.Thread(target=service.serve_forever, daemon=True).start()
            stack.callback(service.server_close)
            stack.callback(service.shutdown)
            ports.append(service.server_port)
        dst, a, b = ports
        url = f"http://fixture.invalid:{dst}/prices"
        for lib in [net._requests_mod, None]:
            with patch.object(net, "_requests_mod", lib):
                for proxy in [None, a, b, None, a]:
                    if proxy:
                        os.environ["http_proxy"] = f"http://127.0.0.1:{proxy}"
                    else:
                        os.environ.pop("http_proxy", None)
                    result = json.loads(
                        net.smart_get(
                            url,
                            route_group="overseas",
                            validator=lambda raw: "port" in raw,
                        )
                    )
                    assert result["port"] == (proxy or dst), result
                    assert net.smart_post_json(url, {}, route_group="overseas")[
                        "port"
                    ] == (proxy or dst)
                    assert (
                        json.loads(
                            net.smart_get(
                                url.replace("fixture.invalid", "127.0.0.1"),
                                route_group="overseas",
                            )
                        )["port"]
                        == dst
                    )
                print(
                    "requests" if lib else "urllib",
                    "off / A / B / off / A; GET, POST, loopback passed",
                )

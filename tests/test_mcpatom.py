import contextlib
import http.client
import io
import json
import socket
import struct
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Literal, Optional, TypedDict

import pytest

import mcpatom
from mcpatom import Server

if TYPE_CHECKING:

    class OnlyAtCheckTime: ...


def srv(**kwargs):
    return Server("test-server", version="0.0.1", **kwargs)


def request(method, params=None, id=1):
    msg = {"jsonrpc": "2.0", "id": id, "method": method}
    if params is not None:
        msg["params"] = params
    return msg


def srv_tools(s):
    return s.handle_message(request("tools/list"))["result"]["tools"]


# every result carries these, whichever era the client speaks
MODERN = {"resultType": "complete", "_meta": {mcpatom._META_SERVER_INFO: {"name": "test-server", "version": "0.0.1"}}}
CACHEABLE = mcpatom._CACHEABLE


def result(resp):
    """Assert the MODERN fields, then strip them."""
    assert resp["result"] | MODERN == resp["result"]
    return {k: v for k, v in resp["result"].items() if k not in MODERN}


def test_discover_and_per_request_version():
    s = srv(instructions="Search before you modify.")
    resp = s.handle_message(request("server/discover", {"_meta": {mcpatom._META_VERSION: "2026-07-28"}}, id=3))
    assert resp == {
        "jsonrpc": "2.0",
        "id": 3,
        "result": {
            **MODERN,
            "supportedVersions": ("2026-07-28",),
            "capabilities": {"tools": {}},
            "instructions": "Search before you modify.",
            **CACHEABLE,
        },
    }

    # A version we don't speak per-request is rejected with the supported list; the client
    # retries. Legacy versions count: they are only reachable through initialize.
    for version in "2099-01-01", "2025-11-25":
        resp = s.handle_message(request("tools/list", {"_meta": {mcpatom._META_VERSION: version}}))
        assert resp["error"] == {
            "code": mcpatom.UNSUPPORTED_PROTOCOL_VERSION,
            "message": "unsupported protocol version",
            "data": {"supported": ("2026-07-28",), "requested": version},
        }
    resp = s.handle_message(request("tools/list", {"_meta": {mcpatom._META_VERSION: "2026-07-28"}}))
    assert result(resp) == {"tools": [], **CACHEABLE}


def test_initialize():
    s = srv(instructions="Search before you modify.")

    @s.resource("app://doc")
    def doc() -> str:
        """Doc."""
        return ""

    for version in mcpatom.PROTOCOL_VERSIONS:
        resp = s.handle_message(request("initialize", {"protocolVersion": version}, id=7))
        assert resp == {
            "jsonrpc": "2.0",
            "id": 7,
            "result": {
                **MODERN,
                "protocolVersion": version,
                "capabilities": {"tools": {}, "resources": {}},  # prompts absent: none registered
                "serverInfo": {"name": "test-server", "version": "0.0.1"},
                "instructions": "Search before you modify.",
            },
        }

    # An unknown version gets a counter-offer, never a rejection.
    resp = srv().handle_message(request("initialize", {"protocolVersion": "2024-11-05"}))
    assert resp["result"]["protocolVersion"] == "2025-06-18"


def test_schema_generation():
    s = srv()
    marker = object()  # non-str Annotated metadata is someone else's protocol: ignored

    @s.tool
    def echo(
        a: Annotated[str, "Search query syntax."],
        _b: Annotated[int, marker],
        _c: float,
        _d: bool,
        _e: list[str],
        _f: Literal["x", "y"],
        _g: str | None,
        _h: list,
        _i: Optional[Literal["x", "y"]] = None,  # noqa: UP045 (typing.Union origin, deliberately distinct from _g)
        _j: Annotated[Literal["name", "date"], marker, "Sort order."] | None = None,
    ) -> str:
        """Echo things back."""
        return a

    [t] = srv_tools(s)
    assert t == {
        "name": "echo",
        "description": "Echo things back.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "a": {"type": "string", "description": "Search query syntax."},
                "_b": {"type": "integer"},
                "_c": {"type": "number"},
                "_d": {"type": "boolean"},
                "_e": {"type": "array", "items": {"type": "string"}},
                "_f": {"enum": ["x", "y"]},
                "_g": {"type": ["string", "null"]},
                "_h": {"type": "array"},
                "_i": {"enum": ["x", "y", None], "default": None},
                "_j": {"enum": ["name", "date", None], "description": "Sort order.", "default": None},
            },
            "required": ["a", "_b", "_c", "_d", "_e", "_f", "_g", "_h"],
        },
    }


def test_defaults_publish_in_schemas():
    s = srv()
    sentinel: object = object()

    @s.tool
    def t(_a: int = 8080, _b: str | None = None, _c: list = sentinel) -> str:  # ty: ignore[invalid-parameter-default]
        """T."""
        return ""

    [tool] = srv_tools(s)
    assert tool["inputSchema"]["properties"] == {
        "_a": {"type": "integer", "default": 8080},
        "_b": {"type": ["string", "null"]},  # None is an absent-argument sentinel, not a default
        "_c": {"type": "array"},  # a non-JSON default (a sentinel) cannot enter the schema
    }


def test_typeddict_schemas():
    s = srv()

    class Query(TypedDict, total=False):
        tag: str

    class Report(TypedDict):
        count: int
        label: Annotated[str, "Display label."]

    @s.tool
    def report(query: Query) -> Report:
        """Report."""
        return {"count": 3, "label": "x"}

    [tool] = srv_tools(s)
    # total=False means no required keys.
    assert tool["inputSchema"]["properties"]["query"] == {
        "type": "object",
        "properties": {"tag": {"type": "string"}},
    }
    # A TypedDict return annotation publishes the matching outputSchema.
    assert tool["outputSchema"] == {
        "type": "object",
        "properties": {"count": {"type": "integer"}, "label": {"type": "string", "description": "Display label."}},
        "required": ["count", "label"],
    }


def test_explicit_schemas_bypass_generation():
    s = srv()
    out = {"type": "object", "properties": {"n": {"type": "integer"}}}

    @s.tool(input_schema={}, output_schema=out)
    def opaque(**kwargs) -> str:
        """Takes anything."""
        return str(kwargs)

    # The bypass must be complete: this annotation cannot evaluate at runtime.
    @s.tool(input_schema={"type": "object"})
    def exotic(x: "OnlyAtCheckTime") -> str:
        """Signature the generator cannot express."""
        return ""

    tools = {t["name"]: t for t in srv_tools(s)}
    assert tools["opaque"]["inputSchema"] == {}  # falsy but legal: must not fall back to generation
    assert tools["opaque"]["outputSchema"] == out
    assert tools["exotic"]["inputSchema"] == {"type": "object"}
    assert "outputSchema" not in tools["exotic"]


def test_registration_failures():
    s = srv()

    # The likeliest first-session error names the function and the parameter.
    with pytest.raises(TypeError, match=r"bad_type: parameter 'x': unsupported annotation"):

        @s.tool
        def bad_type(x: dict) -> str:
            """Unsupported param type."""
            return str(x)

    with pytest.raises(TypeError, match="needs a type annotation"):

        @s.tool
        def unannotated(x) -> str:
            """Missing annotation."""
            return str(x)

    with pytest.raises(TypeError, match="async def is unsupported"):

        @s.tool
        async def slow() -> str:
            """Async tools can never work in a sync server."""
            return ""

    with pytest.raises(TypeError):

        @s.tool(extra={"icon": object()})  # would otherwise poison every tools/list response
        def decorated() -> str:
            """Decorated."""
            return ""

    @s.tool
    def once() -> str:
        """First."""
        return ""

    with pytest.raises(ValueError, match="duplicate tool"):
        s.tool(once)


def test_tools_call_result_shapes():
    s = srv()

    @s.tool
    def shout(word: str) -> str:
        """Shout."""
        return word.upper()

    @s.tool
    def quiet() -> None:
        """Returns nothing."""

    @s.tool
    def hello() -> dict:
        """Hello."""
        return {"hello": "こんにちは"}

    @s.tool
    def items() -> list:
        """Items."""
        return ["a", "b"]

    resp = s.handle_message(request("tools/call", {"name": "shout", "arguments": {"word": "hi"}}))
    assert result(resp) == {"content": [{"type": "text", "text": "HI"}]}

    resp = s.handle_message(request("tools/call", {"name": "quiet"}))  # arguments omitted: no-arg call
    assert result(resp) == {"content": []}  # None is no content, not the text "null"

    resp = s.handle_message(request("tools/call", {"name": "hello"}))
    assert result(resp) == {
        "content": [{"type": "text", "text": '{"hello": "こんにちは"}'}],
        "structuredContent": {"hello": "こんにちは"},
    }

    resp = s.handle_message(request("tools/call", {"name": "items"}))
    assert "structuredContent" not in resp["result"]  # must be a JSON object; lists stay text-only

    # Recorded decision: any exception from the call, this binding failure
    # included, is isError content, never JSON-RPC -32602.
    resp = s.handle_message(request("tools/call", {"name": "shout", "arguments": {"wrong": 1}}))
    assert "error" not in resp
    assert resp["result"]["isError"] is True
    [block] = resp["result"]["content"]
    assert block["type"] == "text" and block["text"].startswith("TypeError: ")

    # Only an unknown tool name is a protocol-level fault.
    resp = s.handle_message(request("tools/call", {"name": "nope", "arguments": {}}))
    assert resp["error"]["code"] == mcpatom.INVALID_PARAMS


def test_tool_tuple_returns_multiple_blocks():
    s = srv()
    link = {"type": "resource_link", "uri": "app://x", "name": "x"}

    @s.tool
    def screenshot():
        """Screenshot with caption and a link."""
        return mcpatom.Image(b"\x89PNG", "image/png"), "viewport 800x600", link, {"n": 1}, {"type": "sedan"}

    resp = s.handle_message(request("tools/call", {"name": "screenshot"}))
    assert result(resp) == {
        "content": [
            {"type": "image", "data": "iVBORw==", "mimeType": "image/png"},
            {"type": "text", "text": "viewport 800x600"},
            link,  # a dict whose "type" names a spec block type passes through verbatim
            {"type": "text", "text": '{"n": 1}'},  # one without stays data
            {"type": "text", "text": '{"type": "sedan"}'},  # ambient "type" keys must not enter the block union
        ]
    }


def test_unserialisable_results_cannot_poison_the_transport():
    # Unserialisable results must fail inside the handler's isError net,
    # never at the transport's json.dumps, which would kill a stdio server.
    s = srv()

    @s.tool
    def bad_result():
        """Unserialisable plain result."""
        return {"when": object()}

    @s.tool
    def bad_block():
        """Verbatim block smuggling bytes."""
        return ({"type": "text", "text": b"raw"},)

    @s.prompt
    def bad_messages():
        """Messages smuggling bytes."""
        return [{"role": "user", "content": {"type": "text", "text": b"raw"}}]

    for name in ("bad_result", "bad_block"):
        resp = s.handle_message(request("tools/call", {"name": name}))
        assert "error" not in resp
        assert resp["result"]["isError"] is True
        json.dumps(resp)  # the response itself stays serialisable
    resp = s.handle_message(request("prompts/get", {"name": "bad_messages"}))
    assert resp["error"]["code"] == mcpatom.INVALID_PARAMS
    json.dumps(resp)


def test_resources():
    s = srv()

    @s.resource("app://search-syntax", mime_type="text/markdown")
    def search_syntax() -> str:
        """Search syntax."""
        return "# Searching"

    @s.resource("app://logo", mime_type="image/png")
    def logo() -> bytes:
        """Logo."""
        return b"\x89PNG"

    resp = s.handle_message(request("resources/read", {"uri": "app://search-syntax"}))
    assert result(resp) == {
        "contents": [{"uri": "app://search-syntax", "mimeType": "text/markdown", "text": "# Searching"}],
        **CACHEABLE,
    }

    # bytes returns become a base64 blob, not text.
    resp = s.handle_message(request("resources/read", {"uri": "app://logo"}))
    assert result(resp) == {
        "contents": [{"uri": "app://logo", "mimeType": "image/png", "blob": "iVBORw=="}],
        **CACHEABLE,
    }

    # Unlike tools/call, read failures are JSON-RPC errors (per spec).
    resp = s.handle_message(request("resources/read", {"uri": "app://nope"}))
    assert resp["error"]["code"] == mcpatom.INVALID_PARAMS


def test_prompts():
    s = srv()

    @s.prompt
    def summarise(topic: Annotated[str, "Topic to cover."], length: str = "short") -> str:
        """Summarise a topic."""
        return f"Write a {length} summary of {topic}."

    fewshot_messages = [
        {"role": "user", "content": {"type": "text", "text": "Example in."}},
        {"role": "assistant", "content": {"type": "text", "text": "Example out."}},
    ]

    @s.prompt
    def fewshot():
        """Few-shot."""
        return fewshot_messages

    [entry, _] = s.handle_message(request("prompts/list"))["result"]["prompts"]
    assert entry["arguments"] == [
        {"name": "topic", "description": "Topic to cover.", "required": True},
        {"name": "length"},
    ]

    resp = s.handle_message(request("prompts/get", {"name": "summarise", "arguments": {"topic": "tea"}}))
    assert resp["result"]["messages"] == [
        {"role": "user", "content": {"type": "text", "text": "Write a short summary of tea."}}
    ]

    # A list return is pre-built message dicts, passed through verbatim.
    resp = s.handle_message(request("prompts/get", {"name": "fewshot"}))
    assert resp["result"]["messages"] == fewshot_messages

    resp = s.handle_message(request("prompts/get", {"name": "nope"}))
    assert resp["error"]["code"] == mcpatom.INVALID_PARAMS

    # Prompt argument values are strings on the wire: any other annotation
    # is a registration error.
    with pytest.raises(TypeError, match="must be annotated str"):
        s.prompt(lambda count=3: "x")


def test_stdio_session_and_recovery():
    out = io.StringIO()
    lines = (
        '{"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}\n'
        '{"jsonrpc": "2.0", "method": "notifications/initialized"}\n'
        "\n"
        "{nope\n"
        "[1, 2]\n"
        '{"jsonrpc": "2.0", "id": 5, "method": "ping"}\n'
    )
    srv().serve_stdio(io.StringIO(lines), out)
    responses = [json.loads(line) for line in out.getvalue().splitlines()]  # one line per response, by construction
    # The notification and blank line produce nothing; framing faults answer
    # with id null (the request's own id is unrecoverable) and serving continues.
    assert [r.get("id") for r in responses] == [0, None, None, 5]
    assert responses[0]["result"]["protocolVersion"] == "2025-06-18"
    assert responses[1]["error"]["code"] == mcpatom.PARSE_ERROR
    assert responses[2]["error"]["code"] == mcpatom.INVALID_REQUEST
    assert result(responses[3]) == {}


def test_stdio_redirects_print_to_stderr():
    # Over the real streams only: stray print() must land in stderr (client
    # logs), not corrupt the protocol on stdout.
    script = (
        f"import sys; sys.path.insert(0, {str(Path(mcpatom.__file__).parent)!r})\n"
        "from mcpatom import Server\n"
        "srv = Server('noisy-server')\n"
        "@srv.tool\n"
        "def noisy() -> str:\n"
        "    'Noisy.'\n"
        "    print('debug chatter')\n"
        "    return 'ok'\n"
        "srv.serve_stdio()\n"
    )
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "noisy"}}
    proc = subprocess.run(
        [sys.executable, "-c", script], input=json.dumps(call), capture_output=True, text=True, timeout=30
    )
    [response] = [json.loads(line) for line in proc.stdout.splitlines()]
    assert response["result"]["content"] == [{"type": "text", "text": "ok"}]
    assert "debug chatter" in proc.stderr


@contextlib.contextmanager
def serve_http(host="127.0.0.1", allowed_origins=None):
    httpd = srv()._http_server(host, 0, allowed_origins)
    # Short poll_interval: shutdown() blocks until serve_forever's poll loop
    # notices the stop flag, 0.5s per server at the default.
    threading.Thread(target=lambda: httpd.serve_forever(poll_interval=0.01), daemon=True).start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}"
    finally:
        httpd.shutdown()
        httpd.server_close()


@pytest.fixture
def http_url():
    with serve_http() as url:
        yield url


def http_request(url, body=None, headers=None, method=None):
    req = urllib.request.Request(url, data=body, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:  # 4xx/5xx responses arrive as exceptions
        return e.code, e.read()


def test_http_transport(http_url):
    status, body = http_request(http_url + "/mcp", PING)
    assert (status, result(json.loads(body))) == (200, {})

    modern = b'{"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {"_meta": {"%s": "2099-01-01"}}}'
    status, body = http_request(http_url + "/mcp", modern % mcpatom._META_VERSION.encode())
    assert (status, json.loads(body)["error"]["code"]) == (400, mcpatom.UNSUPPORTED_PROTOCOL_VERSION)

    status, body = http_request(http_url + "/mcp", b'{"jsonrpc": "2.0", "id": 1, "method": "nope"}')
    assert (status, json.loads(body)["error"]["code"]) == (404, mcpatom.METHOD_NOT_FOUND)

    status, body = http_request(http_url + "/mcp", b'{"jsonrpc": "2.0", "method": "notifications/initialized"}')
    assert (status, body) == (202, b"")

    status, body = http_request(http_url + "/mcp", b"{nope")
    assert status == 400
    assert json.loads(body)["error"]["code"] == mcpatom.PARSE_ERROR

    assert http_request(http_url + "/mcp", method="GET")[0] == 405  # no SSE stream to open
    assert http_request(http_url + "/other", b"{}")[0] == 404


PING = b'{"jsonrpc": "2.0", "id": 1, "method": "ping"}'


def test_http_default_is_localhost_only(http_url):
    assert http_request(http_url + "/mcp", PING, {"Host": "evil.example:80"})[0] == 403
    assert http_request(http_url + "/mcp", PING, {"Origin": "http://evil.example"})[0] == 403
    # A browser on this machine sends a loopback Origin: allowed.
    assert http_request(http_url + "/mcp", PING, {"Origin": "http://localhost:3000"})[0] == 200

    with pytest.raises(ValueError, match="allowed_origins"):
        srv()._http_server("0.0.0.0", 0)
    with serve_http("0.0.0.0", allowed_origins=["mcp.example.com"]) as url:
        assert http_request(url + "/mcp", PING, {"Host": "evil.example"})[0] == 403
        assert http_request(url + "/mcp", PING, {"Host": "mcp.example.com"})[0] == 200
    with serve_http(allowed_origins=[]) as url:  # [] denies everything, no fallback to the default
        assert http_request(url + "/mcp", PING, {"Host": "localhost"})[0] == 403


def test_http_rejected_body_is_not_smuggled(http_url):
    """A rejected request's unread body must not be parsed as a second, self-approving request."""
    smuggled = b"POST /mcp HTTP/1.1\r\nHost: localhost\r\nContent-Length: %d\r\n\r\n%s" % (len(PING), PING)
    received = b""
    with socket.create_connection(("127.0.0.1", int(http_url.rsplit(":", 1)[1])), timeout=2) as sock:
        sock.sendall(
            b"POST /mcp HTTP/1.1\r\nHost: localhost\r\nOrigin: https://evil.example\r\n"
            b"Content-Length: %d\r\n\r\n%s" % (len(smuggled), smuggled)
        )
        try:
            while chunk := sock.recv(4096):
                received += chunk
        except (TimeoutError, ConnectionResetError):  # a regression leaves the connection open
            pass
    assert received.startswith(b"HTTP/1.1 403 Forbidden")
    assert b"200 OK" not in received


def test_http_client_disconnect_is_not_reported(capsys):
    """A client that gives up on a slow call is normal, not a traceback on stderr."""
    s, called, release, threads = Server("t"), threading.Event(), threading.Event(), []

    @s.tool
    def slow() -> str:
        threads.append(threading.current_thread())
        called.set()
        release.wait(5)
        return "done"

    call = b'{"id":1,"method":"tools/call","params":{"name":"slow"}}'
    with s._http_server("127.0.0.1", 0) as httpd:
        threading.Thread(target=lambda: httpd.serve_forever(poll_interval=0.01), daemon=True).start()
        with socket.create_connection(("127.0.0.1", httpd.server_port)) as sock:
            sock.sendall(b"POST /mcp HTTP/1.1\r\nHost: localhost\r\nContent-Length: %d\r\n\r\n%s" % (len(call), call))
            assert called.wait(5)
            # a zero linger resets the connection, so the server's first write fails
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        release.set()
        threads[0].join(5)
        httpd.shutdown()
    assert not threads[0].is_alive()
    assert capsys.readouterr().err == ""


def test_http_other_errors_are_reported(http_url, capsys):
    with pytest.raises(http.client.RemoteDisconnected):
        http_request(http_url + "/mcp", PING, {"Content-Length": "x"})
    assert "ValueError" in capsys.readouterr().err


def test_http_allowed_origins():
    with serve_http(allowed_origins=["*.example.com"]) as url:
        ok = {"Host": "api.example.com"}
        assert http_request(url + "/mcp", PING, ok | {"Origin": "https://api.example.com"})[0] == 200
        assert http_request(url + "/mcp", PING, ok | {"Origin": "https://evil.example"})[0] == 403
        assert http_request(url + "/mcp", PING, {"Host": "api.example.com:8080"})[0] == 200
        assert http_request(url + "/mcp", PING, {"Host": "evil.example"})[0] == 403
        # The list replaces the default: localhost is no longer implied.
        assert http_request(url + "/mcp", PING, {"Host": "localhost"})[0] == 403
        assert http_request(url + "/mcp", PING, {"Origin": "http://localhost:3000"})[0] == 403
    with serve_http(allowed_origins=["*"]) as url:
        assert http_request(url + "/mcp", PING, {"Host": "evil.example", "Origin": "http://elsewhere"})[0] == 200

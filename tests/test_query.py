"""Run the query program locally against a fake Ollama, and against nothing."""

import json
import shutil
import socket
import struct
import subprocess
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from hello_127 import launch, query
from tests.test_tunnel import BUSYBOX, BUSYBOX_SKIP, PERL, PERL_SKIP, RUBY, RUBY_SKIP

PYTHON_FLOOR = shutil.which("python3.10")
NODE = shutil.which("node")
PHP = shutil.which("php")


class FakeOllama(BaseHTTPRequestHandler):
    """Answer /api/chat the way Ollama streams: one JSON object per line."""

    ending = [{"message": {"content": ""}, "done": True}]

    def do_POST(self):
        """Stream three parts of an answer and `ending`, or a 404 for a missing model."""
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if request["model"] != "hf.co/CohereLabs/tiny-aya-global-GGUF:Q4_K_M":
            self.send_response(404)
            self.end_headers()
            self.wfile.write(b'{"error": "model not found"}')
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson")
        self.end_headers()
        parts = [{"message": {"content": p}} for p in ("Hello ", "from ", "the fake.")]
        for part in parts + self.ending:
            self.wfile.write((json.dumps(part) + "\n").encode())

    def do_GET(self):
        """Answer `/` the way Ollama does, with no newline."""
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"Ollama is running")

    def log_message(self, *args):
        """Keep the test output quiet."""


def free_port():
    """Return a TCP port on 127.0.0.1 that nothing is listening on right now."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def read_request(connection):
    """Read one whole HTTP request, headers and body, so a close leaves nothing unread."""
    data = b""
    while b"\r\n\r\n" not in data:
        data += connection.recv(65536)
    head, _, body = data.partition(b"\r\n\r\n")
    length = 0
    for line in head.split(b"\r\n")[1:]:
        name, _, value = line.partition(b":")
        if name.strip().lower() == b"content-length":
            length = int(value)
    while len(body) < length:
        body += connection.recv(65536)


def reset(connection):
    """Close with SO_LINGER at zero seconds, which sends a reset, not a clean end."""
    connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    connection.close()


def query_command(port, language="python", python=sys.executable):
    """Return the command that runs the query program in `language` against port."""
    program = launch.source(query, "ask", "127.0.0.1", port, language=language)
    if language == "node":
        command = [NODE, "-e", program]
    elif language == "php":
        command = [PHP, "-r", program]
    elif language == "ruby":
        command = [RUBY, "-e", program]
    elif language == "perl":
        command = [PERL, "-e", program]
    elif language == "busybox":
        command = [BUSYBOX, "sh", "-c", program]
    else:
        command = [python, "-c", program]
    return command


def run_query(port, language="python", python=sys.executable):
    """Run the query program in `language` against 127.0.0.1:port, and return it."""
    command = query_command(port, language, python)
    return subprocess.run(command, capture_output=True, timeout=10)


class QueryTest(unittest.TestCase):
    """The program that runs inside the container, run here instead."""

    LANGUAGE = "python"

    def ask(self, port, python=sys.executable):
        """Run this class's query program against 127.0.0.1:port."""
        return run_query(port, self.LANGUAGE, python)

    def serve(self, handler):
        """Serve `handler` on a free port in a thread, and return the port."""
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server.server_address[1]

    def one_connection(self, handle):
        """Listen on a free port, pass its first connection to `handle` in a thread.

        Return the port. The listener closes when the test ends.
        """
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        self.addCleanup(listener.close)

        def accept():
            """Take one connection and hand it over."""
            connection, _ = listener.accept()
            handle(connection)

        threading.Thread(target=accept, daemon=True).start()
        return listener.getsockname()[1]

    def test_streams_the_answer(self):
        """The parts print in order, then a newline, exit 0."""
        query = self.ask(self.serve(FakeOllama))
        self.assertEqual(query.returncode, 0)
        self.assertEqual(query.stdout, b"Hello from the fake.\n")

    def test_cut_off_answer(self):
        """A stream that ends before `done` prints what came, then fails, exit 1."""

        class CutOff(FakeOllama):
            """A fake Ollama whose answer stops before the last line."""

            ending = []

        query = self.ask(self.serve(CutOff))
        self.assertEqual(query.returncode, 1)
        self.assertEqual(query.stdout, b"Hello from the fake.\n")
        self.assertEqual(
            query.stderr.decode(),
            "hello-127: the answer was cut off before Ollama finished it\n",
        )

    def test_error_mid_answer(self):
        """An error line in the stream comes through in one line, exit 1."""

        class Failing(FakeOllama):
            """A fake Ollama that fails partway through its answer."""

            ending = [{"error": "model runner has unexpectedly stopped"}]

        query = self.ask(self.serve(Failing))
        self.assertEqual(query.returncode, 1)
        self.assertEqual(query.stdout, b"Hello from the fake.\n")
        self.assertEqual(
            query.stderr.decode(),
            "hello-127: Ollama stopped with an error: "
            "model runner has unexpectedly stopped\n",
        )

    def test_nothing_listening(self):
        """No tunnel: one line that says so, exit 1, no traceback."""
        port = free_port()
        query = self.ask(port)
        self.assertEqual(query.returncode, 1)
        self.assertEqual(
            query.stderr.decode(),
            f"hello-127: nothing answers on 127.0.0.1:{port} here. "
            "Is the tunnel running?\n",
        )

    def test_connection_closed_without_answer(self):
        """A tunnel whose dial failed closes the connection: one line, exit 1."""

        def close(connection):
            """Read the whole request, then close cleanly, unanswered."""
            read_request(connection)
            connection.close()

        query = self.ask(self.one_connection(close))
        self.assertEqual(query.returncode, 1)
        self.assertEqual(
            query.stderr.decode(),
            "hello-127: the tunnel closed the connection. "
            "Is Ollama running on the Mac?\n",
        )

    def test_connection_reset_without_answer(self):
        """A reset in place of a clean close prints the same line, exit 1."""

        def close(connection):
            """Read the whole request, then reset the connection, unanswered."""
            read_request(connection)
            reset(connection)

        query = self.ask(self.one_connection(close))
        self.assertEqual(query.returncode, 1)
        self.assertEqual(
            query.stderr.decode(),
            "hello-127: the tunnel closed the connection. "
            "Is Ollama running on the Mac?\n",
        )

    def test_reset_mid_answer(self):
        """A reset after the first part prints that part, then the cut-off line."""
        printed = threading.Event()

        def answer_then_reset(connection):
            """Send the headers and one part, and reset once the part is printed."""
            read_request(connection)
            part = json.dumps({"message": {"content": "Hello "}}) + "\n"
            connection.sendall(
                b"HTTP/1.0 200 OK\r\nContent-Type: application/x-ndjson\r\n\r\n"
                + part.encode()
            )
            printed.wait(10)
            reset(connection)

        port = self.one_connection(answer_then_reset)
        command = query_command(port, self.LANGUAGE)
        with subprocess.Popen(
            command, stdout=subprocess.PIPE, stderr=subprocess.PIPE
        ) as process:
            seen = b""
            while b"Hello " not in seen:
                chunk = process.stdout.read1(65536)
                if not chunk:
                    break
                seen += chunk
            printed.set()
            rest, stderr = process.communicate(timeout=10)
        self.assertEqual(process.returncode, 1)
        self.assertEqual(seen + rest, b"Hello \n")
        self.assertEqual(
            stderr.decode(),
            "hello-127: the answer was cut off before Ollama finished it\n",
        )

    def test_model_missing(self):
        """Ollama's own error comes through in one line."""

        class NoModels(FakeOllama):
            """A fake Ollama with no models pulled."""

            def do_POST(self):
                """Answer every chat with Ollama's 404."""
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(404)
                self.end_headers()
                self.wfile.write(b'{"error": "model \\"hf.co/CohereLabs/tiny-aya-global-GGUF:Q4_K_M\\" not found"}')

        query = self.ask(self.serve(NoModels))
        self.assertEqual(query.returncode, 1)
        self.assertEqual(
            query.stderr.decode(),
            'hello-127: Ollama answered 404: model "hf.co/CohereLabs/tiny-aya-global-GGUF:Q4_K_M" not found\n',
        )

    @unittest.skipUnless(PYTHON_FLOOR, "python3.10 not on PATH")
    def test_on_python_floor(self):
        """The program runs on the oldest Python a container may have."""
        query = self.ask(self.serve(FakeOllama), python=PYTHON_FLOOR)
        self.assertEqual(query.stdout, b"Hello from the fake.\n")



@unittest.skipUnless(NODE, "node not on PATH")
class JavaScriptQueryTest(QueryTest):
    """The same cases, with query.js in place of query.py."""

    LANGUAGE = "node"
    test_on_python_floor = None


@unittest.skipUnless(PHP, "php not on PATH")
class PhpQueryTest(QueryTest):
    """The same cases, with query.php in place of query.py."""

    LANGUAGE = "php"
    test_on_python_floor = None


@unittest.skipUnless(RUBY, RUBY_SKIP)
class RubyQueryTest(QueryTest):
    """The same cases, with query.rb in place of query.py."""

    LANGUAGE = "ruby"
    test_on_python_floor = None


@unittest.skipUnless(PERL, PERL_SKIP)
class PerlQueryTest(QueryTest):
    """The connection cases, with query.pl in place of query.py.

    With no JSON in perl-base, query.pl asks for `/` instead of a chat, so the chat
    cases are off.
    """

    LANGUAGE = "perl"
    test_streams_the_answer = None
    test_cut_off_answer = None
    test_error_mid_answer = None
    test_reset_mid_answer = None
    test_model_missing = None
    test_on_python_floor = None

    def test_ollama_is_running(self):
        """Ollama's answer to `/` prints with a newline, exit 0."""
        query = self.ask(self.serve(FakeOllama))
        self.assertEqual(query.returncode, 0, query.stderr)
        self.assertEqual(query.stdout, b"Ollama is running\n")

    def test_error_status(self):
        """A status of 400 or more comes through in one line, exit 1."""

        class Broken(FakeOllama):
            """A fake Ollama whose `/` fails."""

            def do_GET(self):
                """Answer `/` with a 500."""
                self.send_response(500)
                self.end_headers()

        query = self.ask(self.serve(Broken))
        self.assertEqual(query.returncode, 1)
        self.assertEqual(query.stderr.decode(), "hello-127: Ollama answered 500\n")



@unittest.skipUnless(BUSYBOX, BUSYBOX_SKIP)
class BusyBoxQueryTest(QueryTest):
    """The connection cases, with query.sh in place of query.py.

    BusyBox has no JSON either, so query.sh asks for `/` like query.pl, and takes the
    Perl cases.
    """

    LANGUAGE = "busybox"
    test_streams_the_answer = None
    test_cut_off_answer = None
    test_error_mid_answer = None
    test_reset_mid_answer = None
    test_model_missing = None
    test_on_python_floor = None
    test_ollama_is_running = PerlQueryTest.test_ollama_is_running
    test_error_status = PerlQueryTest.test_error_status


if __name__ == "__main__":
    unittest.main()

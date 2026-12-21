import subprocess
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        # wakeupProbe: Substrate czeka na 200, zanim uzna agenta za gotowego
        if self.path == "/healthz":
            self._reply(200, "ok")
        else:
            self._reply(404, "not found")

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        prompt = self.rfile.read(length).decode()
        try:
            result = subprocess.run(
                ["claude", "-p", "--permission-mode", "bypassPermissions", prompt],
                capture_output=True, text=True, timeout=600,
            )
        except subprocess.TimeoutExpired:
            self._reply(504, "claude timed out\n")
            return
        if result.returncode == 0:
            self._reply(200, result.stdout)
        else:
            self._reply(500, result.stderr or result.stdout)

    def _reply(self, status, body):
        data = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


if __name__ == "__main__":
    print("tarkan agent listening on :8080", flush=True)
    ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()

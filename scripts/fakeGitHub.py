"""A local stand-in for the GitHub Releases API and download host, for tests.

Serves plain HTTP on 127.0.0.1. Drafts are listed and downloadable only with a
token. Authenticated asset downloads redirect to /storage/ on localhost, another
host, which records any request that still carries the token.
"""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
import urllib.parse

TOKEN = "test-token"


class FakeGitHub:
    def __init__(self, repository):
        self.repository = repository
        self.releases = []
        self.leaked = []
        self.corrupt_uploads = False
        self.corrupt_downloads = False
        self.missing_downloads = 0
        self.next_id = 1
        self.dispatches = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                fake.get(self)

            def do_POST(self):
                fake.post(self)

            def do_PATCH(self):
                fake.patch(self)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.api = self.base
        self.downloads = f"{self.base}/{repository}/releases/download"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *args):
        self.server.shutdown()
        self.server.server_close()

    def identify(self):
        self.next_id += 1
        return self.next_id

    def add(self, tag, assets, draft=True):
        release = dict(id=self.identify(), tag_name=tag, draft=draft, assets=[])
        for name, data in assets.items():
            release["assets"].append(dict(id=self.identify(), name=name, data=data))
        self.releases.append(release)
        return release

    def view(self, release):
        return dict(id=release["id"], tag_name=release["tag_name"], draft=release["draft"],
                    upload_url=f"{self.base}/uploads/repos/{self.repository}/releases/{release['id']}/assets{{?name,label}}",
                    assets=[dict(id=a["id"], name=a["name"], size=len(a["data"])) for a in release["assets"]])

    @staticmethod
    def authorized(handler):
        return handler.headers.get("Authorization") == f"Bearer {TOKEN}"

    @staticmethod
    def reply(handler, status, body=None, headers=()):
        data = b"" if body is None else body if isinstance(body, bytes) else json.dumps(body).encode()
        handler.send_response(status)
        for name, value in headers:
            handler.send_header(name, value)
        handler.send_header("Content-Length", str(len(data)))
        handler.end_headers()
        handler.wfile.write(data)

    def asset(self, identity):
        for release in self.releases:
            for asset in release["assets"]:
                if asset["id"] == identity:
                    return release, asset
        return None, None

    def get(self, handler):
        parts = urllib.parse.urlsplit(handler.path)
        path = parts.path
        api = f"/repos/{self.repository}"
        if path == f"{api}/releases":
            query = urllib.parse.parse_qs(parts.query)
            page, size = int(query.get("page", ["1"])[0]), int(query.get("per_page", ["30"])[0])
            visible = [self.view(r) for r in self.releases if not r["draft"] or self.authorized(handler)]
            return self.reply(handler, 200, visible[(page - 1) * size:page * size])
        if path.startswith(f"{api}/releases/assets/"):
            release, asset = self.asset(int(path.rsplit("/", 1)[1]))
            if asset is None or (release["draft"] and not self.authorized(handler)):
                return self.reply(handler, 404)
            if handler.headers.get("Accept") != "application/octet-stream":
                return self.reply(handler, 200, dict(id=asset["id"], name=asset["name"]))
            storage = self.base.replace("127.0.0.1", "localhost")
            return self.reply(handler, 302, headers=[("Location", f"{storage}/storage/{asset['id']}")])
        if path.startswith(f"/{self.repository}/releases/download/"):
            tag, name = path.split("/")[-2:]
            for release in self.releases:
                if release["tag_name"] == tag and not release["draft"]:
                    for asset in release["assets"]:
                        if asset["name"] == name:
                            if self.missing_downloads:
                                self.missing_downloads -= 1
                                return self.reply(handler, 404)
                            return self.reply(handler, 302, headers=[("Location", f"/storage/{asset['id']}")])
            return self.reply(handler, 404)
        if path.startswith("/storage/"):
            if handler.headers.get("Authorization"):
                self.leaked.append(path)
            _, asset = self.asset(int(path.rsplit("/", 1)[1]))
            if asset is None:
                return self.reply(handler, 404)
            data = asset["data"]
            if self.corrupt_downloads:
                data = bytes([data[0] ^ 1]) + data[1:]
            return self.reply(handler, 200, data)
        self.reply(handler, 404)

    def post(self, handler):
        parts = urllib.parse.urlsplit(handler.path)
        body = handler.rfile.read(int(handler.headers.get("Content-Length", "0")))
        if not self.authorized(handler):
            return self.reply(handler, 401)
        if parts.path.startswith(f"/repos/{self.repository}/actions/workflows/"):
            self.dispatches.append((parts.path.split("/")[-2], json.loads(body)))
            return self.reply(handler, 204)
        if parts.path == f"/repos/{self.repository}/releases":
            request = json.loads(body)
            if any(r["tag_name"] == request["tag_name"] for r in self.releases):
                return self.reply(handler, 422)
            release = self.add(request["tag_name"], {}, draft=request.get("draft", False))
            release["name"] = request.get("name")
            return self.reply(handler, 201, self.view(release))
        prefix = f"/uploads/repos/{self.repository}/releases/"
        if parts.path.startswith(prefix) and parts.path.endswith("/assets"):
            identity = int(parts.path[len(prefix):].split("/")[0])
            name = urllib.parse.parse_qs(parts.query)["name"][0]
            for release in self.releases:
                if release["id"] == identity:
                    if any(a["name"] == name for a in release["assets"]):
                        return self.reply(handler, 422)
                    if self.corrupt_uploads:
                        body = bytes([body[0] ^ 1]) + body[1:]
                    asset = dict(id=self.identify(), name=name, data=body)
                    release["assets"].append(asset)
                    return self.reply(handler, 201, dict(id=asset["id"], name=name, size=len(body)))
        self.reply(handler, 404)

    def patch(self, handler):
        body = handler.rfile.read(int(handler.headers.get("Content-Length", "0")))
        if not self.authorized(handler):
            return self.reply(handler, 401)
        identity = int(handler.path.rsplit("/", 1)[1])
        for release in self.releases:
            if release["id"] == identity:
                release.update(json.loads(body))
                return self.reply(handler, 200, self.view(release))
        self.reply(handler, 404)

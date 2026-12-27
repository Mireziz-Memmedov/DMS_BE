"""Serve isolated QA accounts, database and bundled web assets on loopback."""
import os
import secrets
import subprocess
import tempfile
from pathlib import Path
from threading import Thread
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

os.environ["DJANGO_SETTINGS_MODULE"] = "dms.test_settings"
from django.conf import settings

web = Path(__file__).resolve().parents[1] / "www"
origin = "http://127.0.0.1:18764"
api = "http://127.0.0.1:18765"


class Static(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(web), **kwargs)

    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path.split("?")[0] in ("/index.html", "/chat.html", "/chats.html"):
            data = (web / self.path[1:].split("?")[0]).read_bytes().replace(
                b"https://dms-be-fr6n.onrender.com wss://dms-be-fr6n.onrender.com", b"http://127.0.0.1:18765 ws://127.0.0.1:18765")
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(data)
            return
        if self.path == "/api.js":
            js = (web / "api.js").read_bytes().replace(b"https://dms-be-fr6n.onrender.com", api.encode())
            self.send_response(200)
            self.send_header("Content-Type", "application/javascript")
            self.end_headers()
            self.wfile.write(js)
            return
        super().do_GET()


def run_browser(port=None, password=None):
    with tempfile.TemporaryDirectory(prefix="dms-browser-") as tmp:
        if port:
            settings.DATABASES = {"default": {
                "ENGINE":"django.db.backends.postgresql", "HOST":"127.0.0.1",
                "PORT":port, "USER":"dmsqa", "PASSWORD":password, "NAME":"postgres",
                "OPTIONS":{"connect_timeout":5}
            }}
        else:
            settings.DATABASES["default"]["NAME"] = str(Path(tmp) / "qa.sqlite3")
            settings.DATABASES["default"]["OPTIONS"] = {"transaction_mode":"IMMEDIATE","timeout":15}
        settings.CORS_ALLOWED_ORIGINS = [origin]
        import django
        django.setup()
        from django.core.management import call_command
        from users.models import Conversation, User
        from dms.asgi import application
        from daphne.server import Server
        from twisted.internet import reactor
        call_command("migrate", interactive=False, verbosity=0)
        pw = secrets.token_urlsafe(20)
        a, b, c = [User.objects.create_user(username=x, password=pw, first_name=x) for x in ("Leyla","Murad","Aysel")]
        for peer in [b,c]:
            Conversation.objects.create().participants.add(a,peer)
        http = ThreadingHTTPServer(("127.0.0.1",18764), Static)
        Thread(target=http.serve_forever,daemon=True).start()
        result = []
        def test():
            try:
                result.append(subprocess.run(["node","tests/browser.cjs"], cwd=web.parent, timeout=150,
                    env={**os.environ, "DMS_QA_PASSWORD":pw}).returncode)
            finally:
                reactor.callFromThread(reactor.stop)
        reactor.callWhenRunning(lambda: Thread(target=test,daemon=True).start())
        Server(application=application,endpoints=["tcp:port=18765:interface=127.0.0.1"],verbosity=0).run()
        http.shutdown()
        from django.db import connections
        connections.close_all()
        raise SystemExit(result[0] if result else 1)


if __name__ == "__main__":
    import sys
    if "--postgres" in sys.argv:
        from qa_postgres import run_cluster
        run_cluster(run_browser)
    else:
        run_browser()

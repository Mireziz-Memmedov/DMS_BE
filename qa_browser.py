"""Serve isolated QA accounts, database and bundled web assets on loopback."""
import os
import secrets
import socket
import subprocess
import sys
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
                "CONN_HEALTH_CHECKS":True, "DISABLE_SERVER_SIDE_CURSORS":True,
                "OPTIONS":{"connect_timeout":5,"pool":settings.DB_POOL}
            }}
        else:
            settings.DATABASES["default"]["NAME"] = str(Path(tmp) / "qa.sqlite3")
            settings.DATABASES["default"]["OPTIONS"] = {"transaction_mode":"IMMEDIATE","timeout":15}
        settings.CORS_ALLOWED_ORIGINS = [origin]
        failed_redis = "--redis-down" in sys.argv
        if failed_redis:
            # Reserve a loopback port without listening. No external Redis or data.
            reserved = socket.socket()
            reserved.bind(("127.0.0.1", 0))
            url = f"redis://127.0.0.1:{reserved.getsockname()[1]}"
            settings.CHANNEL_LAYERS = {"default": {
                "BACKEND": "dms.pools.QueuedChannelLayer",
                "CONFIG": {"hosts": [{"address": url, "max_connections": 4,
                                      "socket_connect_timeout": 0.3}]},
            }}
            settings.CACHES["default"] = {
                "BACKEND": "django.core.cache.backends.redis.RedisCache", "LOCATION": url,
                "OPTIONS": {"pool_class": "dms.pools.SharedCachePool", "max_connections": 2,
                            "socket_connect_timeout": 0.3, "timeout": 1},
            }
        if "--delivery" in sys.argv:
            from datetime import timedelta
            settings.SIMPLE_JWT = {**settings.SIMPLE_JWT, "ACCESS_TOKEN_LIFETIME":timedelta(seconds=50)}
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
        class AssetServer(ThreadingHTTPServer):
            request_queue_size = 128
        http = AssetServer(("127.0.0.1",18764), Static)
        Thread(target=http.serve_forever,daemon=True).start()
        result = []
        def test():
            try:
                suite = "delivery" if "--delivery" in sys.argv or failed_redis else "browser"
                args = ["--redis-down"] if failed_redis else []
                result.append(subprocess.run(["node",f"tests/{suite}.cjs",*args], cwd=web.parent, timeout=300,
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

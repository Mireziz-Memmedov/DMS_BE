"""Run schema upgrades and tests only in a new, loopback-only PostgreSQL cluster."""
import os
import secrets
import socket
import subprocess
import shutil
import tempfile
from pathlib import Path

root = Path(__file__).resolve().parent
def exercise(port, password):
    os.environ["DJANGO_SETTINGS_MODULE"] = "dms.test_settings"
    from django.conf import settings
    settings.DATABASES = {"default": {
        "ENGINE": "django.db.backends.postgresql", "HOST": "127.0.0.1",
        "PORT": port, "USER": "dmsqa", "PASSWORD": password,
        "NAME": "postgres", "OPTIONS": {"connect_timeout": 5},
    }}
    import django
    django.setup()
    from django.db import connection
    from django.core.management import call_command
    from django.db.migrations.executor import MigrationExecutor
    with connection.cursor() as c:
        c.execute("SELECT version(), current_database(), inet_server_port()")
        version, db, active = c.fetchone()
        assert db == "postgres" and active == port
        print(version)
    call_command("migrate", "users", "0006", interactive=False, verbosity=0)
    # Reproduce the complete 24-entry live baseline, not just the users app.
    for app in ("contenttypes", "auth", "admin", "sessions"):
        call_command("migrate",app,interactive=False,verbosity=0)
    old = MigrationExecutor(connection).loader.project_state([("users","0006_message_call_duration_message_message_type")]).apps
    user = old.get_model("users", "User").objects.create(username="qa")
    chat = old.get_model("users", "Conversation").objects.create()
    chat.participants.add(user)
    msg = old.get_model("users","Message").objects.create(sender=user, conversation=chat, content="sınaq")
    call_command("dms_preflight", baseline="0006", database_name="postgres", local=True)
    call_command("migrate","users",plan=True)
    call_command("migrate","users","0013",interactive=False,verbosity=0)
    from users.models import HiddenMessage, MessageReaction, Message
    HiddenMessage.objects.create(message_id=msg.pk, user_id=user.pk)
    MessageReaction.objects.create(message_id=msg.pk, user_id=user.pk, emoji="👍")
    call_command("migrate",interactive=False,verbosity=0)
    call_command("showmigrations","users")
    call_command("dms_preflight", baseline="0014", database_name="postgres", local=True)
    from users.models import User
    assert User.objects.get(pk=user.pk).username == "qa"
    assert User.objects.get(pk=user.pk).password == user.password
    assert Message.objects.get(pk=msg.pk).content == msg.content
    assert HiddenMessage.objects.filter(message_id=msg.pk).exists()
    assert MessageReaction.objects.get(message_id=msg.pk).emoji == "👍"
    assert not MigrationExecutor(connection).migration_plan(MigrationExecutor(connection).loader.graph.leaf_nodes())
    with connection.cursor() as c:
        assert "msg_conv_created_idx" in connection.introspection.get_constraints(c, "users_message")
    print("0006 -> 0013 -> latest: rows and index verified")
    call_command("makemigrations", check=True, dry_run=True, interactive=False)
    call_command("test", "users", interactive=False, verbosity=1)


def run_cluster(task=exercise):
    bin_dir = root.parent / ".qa/node_modules/@embedded-postgres/windows-x64/native/bin"
    with tempfile.TemporaryDirectory(prefix="dmsqa-") as tmp:
        data = Path(tmp) / "data"
        if not str(bin_dir).isascii():
            shutil.copytree(bin_dir.parent, Path(tmp) / "native")
            bin_dir = Path(tmp) / "native/bin"
        password = secrets.token_urlsafe(36)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        pw = Path(tmp) / "local-password"
        pw.write_text(password, encoding="ascii")
        subprocess.run([bin_dir / "initdb.exe", "-D", data, "-U", "dmsqa", "-A", "scram-sha-256",
                        "--pwfile", pw, "--locale=C", "-E", "UTF8", "--no-sync"], check=True)
        pw.unlink()
        ctl = [bin_dir / "pg_ctl.exe", "-D", data, "-w"]
        subprocess.run(ctl+["-l", Path(tmp)/"pg.log", "-o", f"-h 127.0.0.1 -p {port}", "start"],check=True)
        try:
            task(port, password)
        finally:
            subprocess.run(ctl+["stop","-m","fast"],check=True)


if __name__ == "__main__":
    run_cluster(exercise)

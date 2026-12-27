"""Read-only deployment checks. Never emit a DSN or server error text."""
import re
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connection
from django.db.migrations.executor import MigrationExecutor


class Command(BaseCommand):
    help = "Check a known PostgreSQL target, migration graph, locks and Redis without applying changes."

    def add_arguments(self, parser):
        parser.add_argument("--baseline", required=True, choices=("0006","0014"))
        parser.add_argument("--database-name", default="neondb")
        parser.add_argument("--endpoint")
        parser.add_argument("--local", action="store_true")

    def handle(self, *args, **options):
        if connection.vendor != "postgresql":
            raise CommandError("PostgreSQL required.")
        host = connection.settings_dict["HOST"]
        if options["local"]:
            if host != "127.0.0.1":
                raise CommandError("Loopback required.")
        else:
            endpoint = options["endpoint"] or ""
            if not re.fullmatch(r"ep-[a-z0-9-]+", endpoint) or not host or not host.endswith(".neon.tech") or host.split(".")[0].removesuffix("-pooler") != endpoint:
                raise CommandError("Neon endpoint mismatch.")
        try:
            self.check_target(options)
        except CommandError:
            raise
        except Exception:
            raise CommandError("Database or Redis verification failed. Check service connectivity privately.") from None

    def check_target(self, options):
        from django.db import transaction
        from django.db.migrations.operations import AddField, AddIndex, CreateModel, AddConstraint
        with transaction.atomic(), connection.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute("SET LOCAL statement_timeout = '8s'")
            cur.execute("SELECT current_database(), pg_is_in_recovery(), pg_total_relation_size('public.users_message')")
            db, replica, size = cur.fetchone()
            if db != options["database_name"] or replica:
                raise CommandError("Database name or primary role mismatch.")
            cur.execute("SELECT count(*) FROM pg_locks WHERE relation = 'public.users_message'::regclass AND pid <> pg_backend_pid() AND (NOT granted OR mode NOT IN ('AccessShareLock', 'RowShareLock'))")
            if cur.fetchone()[0]:
                raise CommandError("Message table currently locked for writing. Retry during a quiet period.")
            executor = MigrationExecutor(connection)
            executor.loader.check_consistent_history(connection)
            applied = sorted(name for app,name in executor.loader.applied_migrations if app=="users")
            if [k[:4] for k in applied] != [f"{i:04}" for i in range(1,int(options["baseline"])+1)]:
                raise CommandError("Migration history mismatch.")
            if any(("users", name) not in executor.loader.graph.nodes for name in applied):
                raise CommandError("Unexpected migration name.")
            state = executor.loader.project_state([("users", applied[-1])])
            existing = set(connection.introspection.table_names(cur))
            for model in state.apps.get_app_config("users").get_models(include_auto_created=True):
                table = model._meta.db_table
                if table not in existing:
                    raise CommandError("Missing baseline table: " + table)
                columns = {f.name for f in connection.introspection.get_table_description(cur,table)}
                if columns != {f.column for f in model._meta.local_fields}:
                    raise CommandError("Column drift: " + table)
            constraints = connection.introspection.get_constraints(cur, "users_message")
            if not any(x["unique"] and x["columns"] == ["client_id"] for x in constraints.values()):
                raise CommandError("Missing message uniqueness.")
            plan = executor.migration_plan(executor.loader.graph.leaf_nodes())
            if options["baseline"] == "0014" and (plan or "msg_conv_created_idx" not in constraints):
                raise CommandError("Pending migrations or missing index.")
            for migration, backwards in plan:
                if backwards or migration.app_label not in ("users","token_blacklist"):
                    raise CommandError(f"Unexpected migration plan: {migration.app_label}.{migration.name}")
                for op in migration.operations:
                    if migration.app_label == "users" and not isinstance(op,(AddField, AddIndex, CreateModel, AddConstraint)):
                        raise CommandError("Review non-additive migration.")
                    if isinstance(op, CreateModel) and migration.app_label + "_" + op.name.lower() in existing:
                        raise CommandError("An unrecorded table already exists.")
            self.stdout.write(f"PostgreSQL OK. Message table {size} bytes. Pending: {len(plan)}")
        if not options["local"]:
            if not settings.REDIS_URL:
                raise CommandError("Redis missing.")
            from redis import Redis
            with Redis.from_url(settings.REDIS_URL, socket_connect_timeout=4, socket_timeout=4) as client:
                if not client.ping():
                    raise CommandError("Redis PING failed.")
                try:
                    clients = client.info("clients")
                except Exception:
                    clients = {}
            if clients:
                self.stdout.write(
                    "Redis PING OK. Clients: "
                    f"{clients.get('connected_clients', 'unknown')} / "
                    f"{clients.get('maxclients', 'unknown')}; "
                    f"blocked: {clients.get('blocked_clients', 'unknown')}"
                )
            else:
                self.stdout.write("Redis PING OK. Client count unavailable.")

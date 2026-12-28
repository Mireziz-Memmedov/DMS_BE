"""Read-only deployment checks. Never emit a DSN or server error text."""
import re
from time import perf_counter
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connection
from django.db.migrations.executor import MigrationExecutor


def _is_client_limit_error(error):
    """Classify the known Redis exhaustion case without exposing its details."""
    return "max number of clients reached" in str(error).lower()


def _redis_preflight(url):
    """PING Redis with one bounded, explicitly closed connection.

    A client-limit error is a controlled degraded-start condition: the login
    throttle has a local fallback, and allowing Daphne to start lets Render
    replace the old process that may be holding the exhausted connections.
    Other Redis failures remain fatal so a misconfigured or unreachable Redis
    service is never silently accepted.
    """
    from redis import Redis
    from redis.exceptions import RedisError

    client = Redis.from_url(
        url,
        max_connections=1,
        socket_connect_timeout=4,
        socket_timeout=4,
        health_check_interval=30,
    )
    try:
        try:
            if not client.ping():
                raise RuntimeError("Redis PING failed")
            try:
                clients = client.info("clients")
            except RedisError as error:
                if _is_client_limit_error(error):
                    return {}, True
                clients = {}
            return clients, False
        except RedisError as error:
            if _is_client_limit_error(error):
                return {}, True
            raise
    finally:
        # Do not leave the preflight connection behind in the service process.
        try:
            client.close()
        except Exception:
            pass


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
        started = perf_counter()
        connection.ensure_connection()
        connected = perf_counter()
        with transaction.atomic(), connection.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute("SET LOCAL statement_timeout = '8s'")
            cur.execute("SELECT current_database(), pg_is_in_recovery(), pg_total_relation_size('public.users_message')")
            db, replica, size = cur.fetchone()
            first_query = perf_counter()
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
            self.stdout.write(
                f"PostgreSQL acquire {(connected-started)*1000:.0f} ms, "
                f"read-only transaction and initial query {(first_query-connected)*1000:.0f} ms, "
                f"schema audit {(perf_counter()-first_query)*1000:.0f} ms"
            )
        if not options["local"]:
            if not settings.REDIS_URL:
                raise CommandError("Redis missing.")
            try:
                started = perf_counter()
                clients, degraded = _redis_preflight(settings.REDIS_URL)
                self.stdout.write(f"Redis check {(perf_counter()-started)*1000:.0f} ms")
            except Exception:
                raise CommandError("Database or Redis verification failed. Check service connectivity privately.") from None
            if degraded:
                self.stdout.write(
                    "Redis preflight degraded: client limit reached; "
                    "local login rate-limit fallback remains active."
                )
            elif clients:
                self.stdout.write(
                    "Redis PING OK. Clients: "
                    f"{clients.get('connected_clients', 'unknown')} / "
                    f"{clients.get('maxclients', 'unknown')}; "
                    f"blocked: {clients.get('blocked_clients', 'unknown')}"
                )
            else:
                self.stdout.write("Redis PING OK. Client count unavailable.")

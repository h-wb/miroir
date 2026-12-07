"""Miroir CLI.

`integrations`, `validate`, and `connections` are read-only: no network, credential
lookup, or runtime imports. `status` and `artifacts` read the metadata store.
`submit` stores and registers a file without loading it. `run` and `import` load
into a local DuckDB file, never into the production warehouse. `serve` serves
the control plane's interface and API with the viewer, or without it
(`--without-viewer`); `view` serves the viewer alone, reading the configuration
and the warehouse and writing nothing (package split, step 10).
"""

import argparse
import json
import os
import sys
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Any

from src.control.config import ConfigurationError, load_miroir
from src.integrations.registry import INTEGRATIONS
from src.kernel.permissions import grantable

if TYPE_CHECKING:
    from src.control.config import ResolvedMiroir
    from src.media.store import ObjectStore
    from src.viewer.database import TimelineDatabase

DEFAULT_METADATA = "sqlite:///.miroir/metadata.sqlite"
DEFAULT_ARTIFACTS = ".miroir/artifacts"
# Requested operations queue behind a running one for the same connection.
EXECUTE_LOCK_WAIT = 3600.0


def main(argv: list[str] | None = None) -> int:
    from src.control.config import metadata_url

    parser = argparse.ArgumentParser(prog="miroir")
    parser.add_argument("--config", type=Path, default=Path("miroir.json"))
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("integrations", help="List bundled connector capabilities")
    commands.add_parser("validate", help="Validate desired configuration locally")
    commands.add_parser("connections", help="List validated connection bindings")
    status = commands.add_parser("status", help="Show recorded sync status")
    status.add_argument("connection", nargs="?")
    run = commands.add_parser("run", help="Sync a connection into a local DuckDB file")
    run.add_argument("connection")
    run.add_argument("--duckdb", type=Path, required=True)
    submit = commands.add_parser("submit", help="Store and register an export file")
    submit.add_argument("connection")
    submit.add_argument("file", type=Path)
    submit.add_argument(
        "--option",
        action="append",
        default=[],
        metavar="NAME=VALUE",
        help="An import option of the file's format (e.g. role=historical)",
    )
    submit.add_argument("--format", help="File format ID; the integration's first")
    submit.add_argument(
        "--artifacts",
        type=Path,
        default=Path(os.environ.get("MIROIR_ARTIFACT_DIR", DEFAULT_ARTIFACTS)),
        help="Directory for retained original files",
    )
    load = commands.add_parser(
        "import", help="Load a registered artifact into a local DuckDB file"
    )
    load.add_argument("connection")
    load.add_argument("artifact")
    load.add_argument("--duckdb", type=Path, required=True)
    load.add_argument(
        "--replay", action="store_true", help="Load again even if already imported"
    )
    listing = commands.add_parser("artifacts", help="List artifacts and their imports")
    listing.add_argument("connection", nargs="?")
    execute = commands.add_parser(
        "execute", help="Run one requested operation (used by the server's executor)"
    )
    execute.add_argument("--duckdb", type=Path, required=True)
    execute.add_argument(
        "--artifacts",
        type=Path,
        default=Path(os.environ.get("MIROIR_ARTIFACT_DIR", DEFAULT_ARTIFACTS)),
        help="Directory where watched folders register their files",
    )
    execute.add_argument("operation")
    serve = commands.add_parser(
        "serve", help="Web interface and HTTP API (needs MIROIR_API_TOKEN)"
    )
    # Only needed without an orchestrator, for the local-subprocess executor;
    # requests run as Prefect flow runs when the configuration has a deployment.
    serve.add_argument("--duckdb", type=Path)
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8765)
    serve.add_argument(
        "--artifacts",
        type=Path,
        default=Path(os.environ.get("MIROIR_ARTIFACT_DIR", DEFAULT_ARTIFACTS)),
        help="Directory for retained original files",
    )
    serve.add_argument(
        "--without-viewer",
        action="store_true",
        help="Serve the control plane alone, without the timeline or the reader"
        " database; `view` serves them",
    )
    view = commands.add_parser(
        "view",
        help="The timeline alone, read-only (needs MIROIR_API_TOKEN and"
        " MIROIR_TIMELINE_DATABASE*)",
    )
    view.add_argument("--host", default="127.0.0.1")
    view.add_argument("--port", type=int, default=8766)
    commands.add_parser(
        "generate-key", help="Print a new MIROIR_SECRET_KEY (Fernet key)"
    )
    credential = commands.add_parser(
        "set-credential",
        help="Store a connection credential in the miroir (reads stdin or prompts)",
    )
    credential.add_argument("connection")
    credential.add_argument("name")
    credentials = commands.add_parser(
        "credentials", help="Manage Miroir access credentials"
    )
    actions = credentials.add_subparsers(dest="credential_action", required=True)
    actions.add_parser("list", help="List credentials without secrets")
    create = actions.add_parser(
        "create", help="Create a token and print its secret once"
    )
    create.add_argument("--name", required=True)
    create.add_argument(
        "--permission",
        action="append",
        required=True,
        help="One of: " + ", ".join(p.name for p in grantable()),
    )
    create.add_argument("--expires-days", type=int)
    revoke = actions.add_parser("revoke", help="Revoke a credential")
    revoke.add_argument("id")
    check = commands.add_parser(
        "check", help="Test a connection's settings and credentials"
    )
    check.add_argument("connection")
    rotate = commands.add_parser(
        "rotate-secrets",
        help="Re-encrypt stored secrets with the first key of MIROIR_SECRET_KEY",
    )
    deployments = commands.add_parser(
        "deployments",
        help="Reconcile Prefect deployments with the configuration's deployment section",
    )
    deployments.add_argument("action", choices=("plan", "apply"))
    refresh = commands.add_parser(
        "refresh", help="Close runs Prefect reports as crashed or cancelled"
    )
    models = commands.add_parser(
        "models", help="Rebuild an analysis in Prefect from loaded data"
    )
    models.add_argument("analysis")
    models.add_argument(
        "--full-refresh",
        action="store_true",
        help="Rebuild incremental tables from scratch",
    )
    analyses = commands.add_parser(
        "analyses", help="List analyses, their linked inputs, and build status"
    )
    backfill = commands.add_parser(
        "media-backfill",
        help="Make thumbnails and media_objects rows for files already stored",
    )
    backfill.add_argument("connection")
    backfill.add_argument("kind", help="Media kind, e.g. screenshots")
    backfill.add_argument(
        "--limit",
        type=int,
        default=10000,
        help="Stored files to walk in this run (the next run continues)",
    )
    backfill.add_argument(
        "--duckdb",
        type=Path,
        help="Development: run here into a local DuckDB file, with --metadata"
        " naming a local SQLite store",
    )
    backfill.add_argument(
        "--metadata",
        help="SQLAlchemy URL of the metadata store; required with --duckdb",
    )
    backfill.add_argument(
        "--retry",
        nargs="?",
        const="failed",
        default="",
        metavar="STATUS[,STATUS]",
        help="Derive again the files recorded with these statuses, after a"
        " decoder incident: failed (the default) and/or unreadable",
    )
    commands_with_store = (
        status,
        run,
        submit,
        load,
        listing,
        execute,
        serve,
        analyses,
    )
    for command in (
        *commands_with_store,
        credential,
        credentials,
        check,
        rotate,
        deployments,
        refresh,
        models,
    ):
        command.add_argument(
            "--metadata",
            default=metadata_url() or DEFAULT_METADATA,
            help="SQLAlchemy URL of the metadata store",
        )
    args = parser.parse_args(argv)
    if args.command == "media-backfill":
        if args.duckdb is not None and not _local_sqlite(args.metadata):
            # A local run would drain the shared queue and move the shared walk.
            print(
                "media-backfill --duckdb needs --metadata naming a local SQLite"
                " file, never the installation's store",
                file=sys.stderr,
            )
            return 2
        args.metadata = args.metadata or metadata_url() or DEFAULT_METADATA

    result: Any
    if args.command == "generate-key":
        from src.control.secrets import generate_key

        print(generate_key())
        return 0
    if args.command == "serve" and not args.config.exists():
        # A new installation starts with an empty miroir; connections are added
        # through the interface. The parent may not exist yet (e.g. a fresh
        # NFS export mounted at a fixed path).
        args.config.parent.mkdir(parents=True, exist_ok=True)
        args.config.write_text(
            json.dumps(
                {"schema_version": 1, "id": "personal", "connections": []}, indent=2
            )
            + "\n"
        )
        print(
            f"Created an empty miroir configuration at {args.config}",
            file=sys.stderr,
        )
    if args.command == "integrations":
        result = [definition.describe() for definition in INTEGRATIONS.values()]
    else:
        try:
            miroir = load_miroir(args.config)
        except ConfigurationError as error:
            print(f"Configuration error: {error}", file=sys.stderr)
            return 2
        if args.command == "validate":
            result = {
                "valid": True,
                "miroir": miroir.id,
                "revision": miroir.revision,
                "connection_count": len(miroir.connections),
            }
        elif args.command == "connections":
            result = [connection.summary() for connection in miroir.connections]
        elif args.command == "view":
            return _view(args, miroir)
        else:
            return _operate(args, miroir)
    print(json.dumps(result, indent=2))
    return 0


def _operate(args: argparse.Namespace, miroir: Any) -> int:
    from src.control.operations import MetadataStore
    from src.control.secrets import SecretKeyError

    ids = [c.config.id for c in miroir.connections]
    if getattr(args, "connection", None) not in (None, *ids):
        print("Unknown connection", file=sys.stderr)
        return 2
    if args.metadata == DEFAULT_METADATA:
        Path(".miroir").mkdir(exist_ok=True)
    store = MetadataStore(args.metadata)
    try:
        if args.command == "credentials":
            return _access_credentials(args, store)
        secrets = _secret_store(store)
        if args.command == "serve":
            return _serve(args, miroir, store, secrets)
        if args.command in ("set-credential", "check", "rotate-secrets"):
            return _credentials(args, store, secrets)
        if args.command in ("deployments", "refresh", "models") or (
            args.command == "media-backfill" and args.duckdb is None
        ):
            return _orchestrate(args, miroir, store, secrets)
        return _with_store(args, miroir, store, ids, secrets)
    except SecretKeyError as error:
        print(str(error), file=sys.stderr)
        return 2
    finally:
        store.engine.dispose()


def _secret_store(store: Any) -> Any:
    """The built-in secret backend, or None when no master key is configured."""
    from src.control.secrets import KEY_VARIABLE, SecretBox, SecretStore

    if not os.environ.get(KEY_VARIABLE):
        return None
    return SecretStore(store, SecretBox.from_environment())


def _orchestrator(args: argparse.Namespace, store: Any, miroir: Any) -> Any:
    """The Prefect adapter when this installation executes through Prefect.

    The configuration's deployment section enables it and is the only source of
    execution settings (decisions 016, 029), so the interface and the CLI plan
    the same deployments.
    """
    if getattr(miroir, "deployment", None) is None:
        return None
    from src.adapters.prefect import PrefectOrchestrator

    return PrefectOrchestrator(
        store,
        # Where flow runs find the configuration (worker or Job mount).
        os.environ.get("MIROIR_PREFECT_CONFIG_PATH", str(args.config.resolve())),
    )


def _object_store(miroir: "ResolvedMiroir") -> "ObjectStore | None":
    if miroir.media is None:
        return None
    from src.media.s3 import from_environment

    store = from_environment(miroir.media)
    if store is None:
        raise ConfigurationError(
            "Set MIROIR_MEDIA_ACCESS_KEY_ID and MIROIR_MEDIA_SECRET_ACCESS_KEY to serve media"
        )
    return store


def _worker_object_store(miroir: "ResolvedMiroir") -> "ObjectStore | None":
    """The bucket for derive runs; without a key they are blocked, not the CLI."""
    if miroir.media is None:
        return None
    from src.media.s3 import from_environment

    return from_environment(miroir.media)


def _timeline_database() -> "TimelineDatabase | None":
    """The read-only warehouse connection, when configured (decision 040).

    Opening it connects nothing: a warehouse that is down shows on the timeline
    page, and the rest of the server starts as before.
    """
    from src.viewer.database import TimelineDatabase, timeline_database_url

    url = timeline_database_url()
    return None if url is None else TimelineDatabase(url)


def _orchestrate(
    args: argparse.Namespace, miroir: Any, store: Any, secrets: Any
) -> int:
    from src.control.service import MiroirService
    from src.kernel.errors import OperationError

    store.migrate()
    orchestrator = _orchestrator(args, store, miroir)
    if orchestrator is None:
        print(
            "No Prefect deployment configured: set deployment.work_pool in the"
            " configuration",
            file=sys.stderr,
        )
        return 2
    service = MiroirService(
        args.config,
        store,
        Path(DEFAULT_ARTIFACTS),
        executor=orchestrator,
        secrets=secrets,
        orchestrator=orchestrator,
    )
    try:
        if args.command == "refresh":
            return _print(service.refresh())
        if args.command == "models":
            return _print(
                {
                    "operation_id": service.request_models(
                        args.analysis, full_refresh=args.full_refresh
                    )
                }
            )
        if args.command == "media-backfill":
            operation_id = service.request_media_backfill(
                args.connection, args.kind, args.limit, _statuses(args.retry)
            )
            return _print({"operation_id": operation_id})
        if args.action == "plan":
            return _print(service.deployments_plan())
        return _print({"applied": service.deployments_apply()})
    except (ConfigurationError, OperationError) as error:
        print(str(error), file=sys.stderr)
        return 1


def _access_credentials(args: argparse.Namespace, store: Any) -> int:
    from src.control.credentials import expiry_in_days
    from src.control.service import InlineExecutor, MiroirService
    from src.kernel.errors import OperationError

    store.migrate()
    service = MiroirService(
        args.config, store, Path(DEFAULT_ARTIFACTS), InlineExecutor(print)
    )
    try:
        if args.credential_action == "list":
            return _print(service.credentials.records())
        if args.credential_action == "create":
            return _print(
                service.credentials.create(
                    args.name, args.permission, expiry_in_days(args.expires_days)
                )
            )
        service.credentials.revoke(args.id)
        return _print({"revoked": args.id})
    except (ConfigurationError, OperationError) as error:
        print(str(error), file=sys.stderr)
        return 1


def _credentials(args: argparse.Namespace, store: Any, secrets: Any) -> int:
    import getpass

    from src.control.secrets import SecretResolutionError
    from src.control.service import InlineExecutor, MiroirService
    from src.kernel.errors import OperationError

    store.migrate()
    if args.command == "rotate-secrets":
        if secrets is None:
            print("Set MIROIR_SECRET_KEY first", file=sys.stderr)
            return 2
        return _print({"rotated": secrets.rotate_all()})
    service = MiroirService(
        args.config, store, Path(DEFAULT_ARTIFACTS), InlineExecutor(print), secrets
    )
    if args.command == "check":
        result = service.check_connection(args.connection)
        _print(result)
        return 0 if result["ok"] else 1
    # Never take the value as an argument: it would land in shell history.
    value = (
        sys.stdin.read().strip()
        if not sys.stdin.isatty()
        else getpass.getpass(f"{args.name}: ")
    )
    try:
        service.set_credential(args.connection, args.name, value)
    except (OperationError, SecretResolutionError) as error:
        print(str(error), file=sys.stderr)
        return 1
    return _print({"stored": args.name, "connection": args.connection})


def _with_store(
    args: argparse.Namespace, miroir: Any, store: Any, ids: list, secrets: Any
) -> int:
    from src.kernel.errors import OperationError

    store.migrate()
    selected = [args.connection] if getattr(args, "connection", None) else ids
    if args.command == "status":
        from src.control.service import InlineExecutor, MiroirService

        service = MiroirService(
            args.config, store, Path(DEFAULT_ARTIFACTS), InlineExecutor(lambda _: None)
        )
        result = [service.connection(c)["status"] for c in selected]
        return _print(result)
    if args.command == "analyses":
        from src.control.service import InlineExecutor, MiroirService

        service = MiroirService(
            args.config, store, Path(DEFAULT_ARTIFACTS), InlineExecutor(lambda _: None)
        )
        return _print(service.analyses())
    if args.command == "artifacts":
        result = [
            {**artifact, "imports": store.artifact_imports(artifact["id"])}
            for c in selected
            for artifact in store.list_artifacts(miroir.id, c)
        ]
        return _print(result)
    if args.command == "submit":
        from src.control.artifacts import submit_artifact
        from src.integrations.validation import InvalidArtifact

        connection = next(
            c for c in miroir.connections if c.config.id == args.connection
        )
        try:
            options = dict(option.split("=", 1) for option in args.option)
            artifact, created = submit_artifact(
                miroir,
                connection,
                args.file,
                options,
                store=store,
                root=args.artifacts,
                origin="local",
                input_format=args.format,
            )
        except (InvalidArtifact, OperationError, OSError, ValueError) as error:
            print(f"Submit failed: {error}", file=sys.stderr)
            return 1
        return _print({"artifact": artifact, "new": created})

    import dlt

    from src.control.runner import (
        AlreadyImported,
        IngestionFailed,
        execute_operation,
        import_artifact,
        run_connection,
    )
    from src.control.secrets import SecretKeyError, SecretResolutionError, make_resolver

    common: dict[str, Any] = {
        "store": store,
        "destination": dlt.destinations.duckdb(credentials=str(args.duckdb)),
        "resolve_credentials": make_resolver(secrets),
        "pipelines_dir": str(args.duckdb.parent / f"{args.duckdb.stem}.dlt"),
        # Watched folders register their files here, like the server does.
        "artifact_root": getattr(args, "artifacts", None)
        or Path(os.environ.get("MIROIR_ARTIFACT_DIR", DEFAULT_ARTIFACTS)),
    }
    try:
        if args.command in ("execute", "media-backfill"):
            common["object_store"] = _worker_object_store(miroir)
        if args.command == "media-backfill":
            outcome = _backfill_here(args, miroir, store, common)
        elif args.command == "execute":
            outcome = execute_operation(
                miroir,
                args.operation,
                lock_wait=EXECUTE_LOCK_WAIT,
                # A queued request checks the configuration again before dbt.
                reload=lambda: load_miroir(args.config),
                **common,
            )
        elif args.command == "run":
            outcome = run_connection(miroir, args.connection, origin="local", **common)
        else:
            outcome = import_artifact(
                miroir,
                args.connection,
                args.artifact,
                replay=args.replay,
                origin="local",
                **common,
            )
    except AlreadyImported as error:
        return _print({"already_imported": True, "operation_id": error.operation_id})
    except (
        IngestionFailed,
        SecretResolutionError,
        SecretKeyError,
        OperationError,
    ) as error:
        print(f"Run failed: {error}", file=sys.stderr)
        return 1
    printed = asdict(outcome)
    if args.command == "media-backfill":
        printed["detail"] = store.attempts(outcome.operation_id)[-1][
            "transformation_detail"
        ]
    return _print(printed)


def _backfill_here(
    args: argparse.Namespace, miroir: Any, store: Any, common: dict[str, Any]
) -> Any:
    from src.control.runner import execute_operation, request_derive
    from src.kernel.errors import OperationError
    from src.media.backfill import backfill_options

    if miroir.media is None:
        raise OperationError("Media is not configured")
    if common["object_store"] is None:
        raise OperationError(
            "Set MIROIR_MEDIA_ACCESS_KEY_ID and MIROIR_MEDIA_SECRET_ACCESS_KEY first"
        )
    connection = next(c for c in miroir.connections if c.config.id == args.connection)
    operation_id = request_derive(
        miroir,
        args.connection,
        store=store,
        origin="local",
        submit=lambda operation: None,
        backfill=backfill_options(
            connection.integration.media, args.kind, args.limit, _statuses(args.retry)
        ),
        join=False,
    )
    assert operation_id is not None  # a backfill never joins
    return execute_operation(
        miroir, operation_id, lock_wait=EXECUTE_LOCK_WAIT, **common
    )


def _statuses(text: str) -> tuple[str, ...]:
    return tuple(part.strip() for part in text.split(",") if part.strip())


def _local_sqlite(url: str | None) -> bool:
    from sqlalchemy.engine import make_url
    from sqlalchemy.exc import ArgumentError

    if not url:
        return False
    try:
        parsed = make_url(url)
    except ArgumentError:
        return False
    return parsed.get_backend_name() == "sqlite" and parsed.database not in (
        None,
        "",
        ":memory:",
    )


def _print(result: Any) -> int:
    print(json.dumps(result, indent=2))
    return 0


def _absolute_sqlite(url: str) -> str:
    """The URL with a relative SQLite file resolved from this working directory."""
    from sqlalchemy.engine import make_url

    parsed = make_url(url)
    path = parsed.database
    if (
        parsed.get_backend_name() != "sqlite"
        or not path
        or path == ":memory:"
        or Path(path).is_absolute()
    ):
        return url
    return parsed.set(database=str(Path(path).resolve())).render_as_string(
        hide_password=False
    )


def _api_token() -> str | None:
    token = os.environ.get("MIROIR_API_TOKEN", "")
    if len(token) < 16:
        print("Set MIROIR_API_TOKEN (16+ characters) to serve", file=sys.stderr)
        return None
    return token


def _view(args: argparse.Namespace, miroir: "ResolvedMiroir") -> int:
    """The viewer alone: the configuration read when it answers, the reader
    database and the media key from the environment, the API token for the
    same login as `serve`'s. No metadata store, master key or Prefect."""
    import uvicorn

    from src.cli.view import viewer_app, viewer_settings
    from src.viewer.database import NOT_CONFIGURED, TimelineConfigurationError

    token = _api_token()
    if token is None:
        return 2
    try:
        object_store = _object_store(miroir)
        timeline = _timeline_database()
    except (ConfigurationError, TimelineConfigurationError) as error:
        print(error, file=sys.stderr)
        return 2
    if timeline is None:
        print(NOT_CONFIGURED, file=sys.stderr)
        return 2
    config = args.config.resolve()
    settings = viewer_settings(
        timeline, lambda: load_miroir(config), lambda: object_store
    )
    uvicorn.run(viewer_app(token, settings), host=args.host, port=args.port)
    return 0


def _serve(args: argparse.Namespace, miroir: Any, store: Any, secrets: Any) -> int:
    import uvicorn

    from src.control.service import MiroirService, SubprocessExecutor
    from src.web.app import METRICS_TOKEN_REUSED

    token = _api_token()
    if token is None:
        return 2
    metrics_token = os.environ.get("MIROIR_METRICS_TOKEN") or None
    if metrics_token == token:
        print(METRICS_TOKEN_REUSED, file=sys.stderr)
        return 2
    try:
        object_store = _object_store(miroir)
    except ConfigurationError as error:
        print(error, file=sys.stderr)
        return 2
    timeline = None
    if not args.without_viewer:
        # Without the viewer, the reader's settings are never read.
        from src.viewer.database import TimelineConfigurationError

        try:
            timeline = _timeline_database()
        except TimelineConfigurationError as error:
            print(error, file=sys.stderr)
            return 2
    store.migrate()
    orchestrator = _orchestrator(args, store, miroir)
    if orchestrator is None and args.duckdb is None:
        print(
            "Set deployment.work_pool in the configuration or pass --duckdb",
            file=sys.stderr,
        )
        return 2
    executor = orchestrator or SubprocessExecutor(
        [
            "--config",
            str(args.config.resolve()),
            "execute",
            "--duckdb",
            str(args.duckdb.resolve()),
            "--artifacts",
            str(args.artifacts.resolve()),
            "--metadata",
            _absolute_sqlite(args.metadata),
        ]
    )
    if secrets is None:
        print(
            "MIROIR_SECRET_KEY is not set: credentials cannot be stored in the "
            "miroir (generate one with `miroir generate-key`)",
            file=sys.stderr,
        )
    service = MiroirService(
        args.config.resolve(),
        store,
        args.artifacts.resolve(),
        executor=executor,
        secrets=secrets,
        orchestrator=orchestrator,
        object_store=object_store,
    )
    if args.without_viewer:
        from src.cli.compose import admin_app

        # The admin part alone; `view` serves the viewer (package split, step 10).
        app = admin_app(service, token, metrics_token=metrics_token)
    else:
        from src.cli.compose import web_app
        from src.cli.view import viewer_settings

        # The shell, the admin part and the viewer, with what the viewer reads
        # of the installation (package split, steps 6 and 8).
        viewer = viewer_settings(timeline, service.miroir, lambda: object_store)
        app = web_app(service, token, metrics_token=metrics_token, viewer=viewer)
    if orchestrator is not None:
        from src.adapters.prefect import set_up_logging

        set_up_logging()
    uvicorn.run(app, host=args.host, port=args.port)
    return 0

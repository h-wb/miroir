"""Application services shared by the CLI and the HTTP API.

Everything a person can do goes through here: read status, request a sync,
submit and import files, and edit configuration. Transports only translate
requests and responses. Execution is handed to an executor, so the same request
can run in-process, in a subprocess, or (later) as a Prefect flow run.
"""

import hashlib
import logging
import secrets as random_secrets
import subprocess
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Protocol

from src.control.config import (
    ConfigurationError,
    ResolvedAnalysis,
    ResolvedConnection,
    ResolvedMiroir,
    file_revision,
    load_miroir,
    load_miroir_id,
    save_miroir,
)
from src.control.operations import ArtifactOrigin, ConnectionBusy, MetadataStore
from src.control.secrets import SecretResolutionError, SecretStore, make_resolver
from src.kernel.errors import OperationError
from src.media import uploads
from src.media.backfill import backfill_options
from src.media.kinds import derived_kind
from src.media.store import ObjectStore

REPO = Path(__file__).resolve().parents[2]
# A request with no run after this long was never handed to an executor.
NEVER_STARTED_AFTER = timedelta(hours=1)
log = logging.getLogger(__name__)


def credential_expiry(days: int | None) -> datetime | None:
    if days is None:
        return None
    if days < 1:
        raise OperationError("Credential expiry must be a positive number of days")
    try:
        return datetime.now(timezone.utc) + timedelta(days=days)
    except OverflowError:
        raise OperationError("Credential expiry is too far in the future") from None


class Executor(Protocol):
    def submit(self, operation_id: str) -> None: ...


class Orchestrator(Executor, Protocol):
    """The orchestrator seam (decision 013): an executor that also keeps its
    deployments in step with the configuration and reports how runs ended."""

    def plan(self, miroir: ResolvedMiroir) -> list[dict[str, Any]]: ...

    def apply(self, miroir: ResolvedMiroir, changes: list[dict[str, Any]]) -> None: ...

    def observe(self, miroir: ResolvedMiroir) -> list[dict[str, Any]]: ...

    def waiting(self, backend_run_id: str) -> bool:
        """Whether a submitted run is still scheduled, pending or running."""
        ...


@dataclass
class InlineExecutor:
    """Runs the operation before returning. Failures are on the attempt record."""

    execute: Callable[[str], Any]

    def submit(self, operation_id: str) -> None:
        try:
            self.execute(operation_id)
        except Exception:  # noqa: BLE001 - the runner recorded it; status shows it
            log.info("Operation %s failed; see its attempt record", operation_id)


@dataclass
class SubprocessExecutor:
    """Runs each operation as `miroir execute` in its own process.

    A crash or kill only affects that operation, as on a worker. Finished
    children are reaped on the next submission.
    """

    arguments: list[str]
    children: list[subprocess.Popen] = field(default_factory=list)

    def submit(self, operation_id: str) -> None:
        self.children = [child for child in self.children if child.poll() is None]
        self.children.append(
            subprocess.Popen(
                [sys.executable, "-m", "src.cli", *self.arguments, operation_id],
                cwd=REPO,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
            )
        )


@dataclass
class MiroirService:
    config_path: Path
    store: MetadataStore
    artifact_root: Path
    executor: Executor
    # None when MIROIR_SECRET_KEY is not set: built-in secrets are unavailable,
    # external (env/fnox) references still work.
    secrets: SecretStore | None = None
    # The Prefect adapter when an orchestrator is configured (decision 013). It is
    # then also the executor; without it, requests run as local subprocesses.
    orchestrator: Orchestrator | None = None
    object_store: ObjectStore | None = None
    _miroir_id: str | None = field(default=None, init=False, repr=False, compare=False)

    def resolver(self) -> Callable[[ResolvedConnection], dict[str, str]]:
        return make_resolver(self.secrets)

    def miroir(self) -> ResolvedMiroir:
        miroir = load_miroir(self.config_path)
        if self._miroir_id is None:
            self._miroir_id = miroir.id
        return miroir

    def _credential_miroir_id(self) -> str:
        if self._miroir_id is None:
            self._miroir_id = load_miroir_id(self.config_path)
        return self._miroir_id

    def _connection(
        self, miroir: ResolvedMiroir, connection_id: str
    ) -> ResolvedConnection:
        for connection in miroir.connections:
            if connection.config.id == connection_id:
                return connection
        raise OperationError("Unknown connection")

    def request_media_uploads(
        self, connection_id: str, kind: str, objects: object
    ) -> list[dict[str, Any]]:
        miroir = self.miroir()
        connection = self._connection(miroir, connection_id)
        results = uploads.request_uploads(
            miroir.media, self.object_store, connection.media, kind, objects
        )
        # A file found present may be one whose confirmation was lost.
        self._queue_derive(miroir, connection, kind, objects, results, "present")
        return results

    def confirm_media(
        self, connection_id: str, kind: str, objects: object
    ) -> list[dict[str, Any]]:
        miroir = self.miroir()
        connection = self._connection(miroir, connection_id)
        results = uploads.confirm_uploads(
            miroir.media, self.object_store, connection.media, kind, objects
        )
        self._queue_derive(miroir, connection, kind, objects, results, "stored")
        return results

    def _queue_derive(
        self,
        miroir: ResolvedMiroir,
        connection: ResolvedConnection,
        kind: str,
        objects: object,
        results: list[dict[str, Any]],
        status: str,
    ) -> None:
        """Queue stored files of a kind with thumbnails, and ask for a derive run.

        The queue is written before the answer, so a device that is told a file
        is stored never leaves it underived. The run is only requested: if that
        fails, the queue waits for the next request or a backfill.
        """
        if derived_kind(connection.integration.media, kind) is None:
            return
        assert isinstance(objects, list)  # validated by request/confirm
        now = datetime.now(timezone.utc)
        found = [
            (item["key"], item["size"], now)
            for item, result in zip(objects, results, strict=True)
            if result["status"] == status
        ]
        if not found:
            return
        try:
            self.store.media_queue.add_pending_media(
                miroir.id, connection.config.id, kind, found
            )
        except Exception as error:
            log.exception(
                "Stored media of %s could not be queued", connection.config.id
            )
            raise OperationError(
                "Stored files could not be recorded; send them again"
            ) from error
        try:
            self._request_derive(miroir, connection.config.id, "webhook")
        except ConnectionBusy:
            pass  # another request is deciding now; its run starts after this one
        except Exception:  # the queue keeps the files
            log.warning(
                "Derive run for %s could not be requested",
                connection.config.id,
                exc_info=True,
            )

    def _request_derive(
        self,
        miroir: ResolvedMiroir,
        connection_id: str,
        origin: Any,
        backfill: dict[str, Any] | None = None,
    ) -> str | None:
        from src.control.runner import request_derive

        def submit(operation: Any) -> None:
            # Prepared only when a run is recorded, not on every confirmation.
            self._submit(operation.id, prepare=connection_id)

        return request_derive(
            miroir,
            connection_id,
            store=self.store,
            origin=origin,
            submit=submit,
            backfill=backfill,
            join=backfill is None,
            still_waiting=self.orchestrator.waiting if self.orchestrator else None,
        )

    def request_media_backfill(
        self, connection_id: str, kind: str, limit: int, retry: tuple[str, ...] = ()
    ) -> str:
        """Ask the worker to walk the bucket for files stored before thumbnails."""
        miroir = self.miroir()
        if miroir.media is None:
            raise OperationError("Media is not configured")
        connection = self._connection(miroir, connection_id)
        options = backfill_options(connection.integration.media, kind, limit, retry)
        operation_id = self._request_derive(miroir, connection_id, "request", options)
        assert operation_id is not None  # a backfill never joins
        return operation_id

    def _dashboards(
        self, miroir: ResolvedMiroir, analysis: ResolvedAnalysis
    ) -> list[dict[str, Any]]:
        metabase = miroir.links.metabase
        if not metabase:
            return []
        return [
            {"name": name, "url": f"{metabase.rstrip('/')}/dashboard/{id_}"}
            for name, id_ in analysis.config.dashboards.items()
        ]

    # ---- Analyses (decision 022) ------------------------------------------------

    def packages(self) -> list[dict[str, Any]]:
        from src.analyses.catalog import PACKAGES

        return [package.describe() for package in PACKAGES.values()]

    def analysis_summary(
        self, miroir: ResolvedMiroir, analysis: ResolvedAnalysis
    ) -> dict[str, Any]:
        from src.control.analysis import analysis_plan

        plan = analysis_plan(analysis)
        status = self.store.analysis_status(
            miroir.id, analysis.id, [c.config.id for c in analysis.inputs.values()]
        )
        if status["state"] == "current" and status["built_receipt"] != plan.receipt:
            status["state"] = "stale"
            status["detail"] = "Rebuild to apply the current settings and models"
        elif status["state"] == "stale" and status["last_outcome"] == "failed":
            status["detail"] = status["last_detail"]
        return {
            "id": analysis.id,
            "package": analysis.package.describe(),
            "inputs": {
                role: {
                    "title": spec.title,
                    "required": spec.required,
                    "connection": analysis.inputs[role].config.id
                    if role in analysis.inputs
                    else None,
                    "last_load": self.store.connection_status(
                        miroir.id, analysis.inputs[role].config.id
                    )["last_ingestion_success"]
                    if role in analysis.inputs
                    else None,
                }
                for role, spec in analysis.package.inputs.items()
            },
            "timezone": analysis.config.timezone,
            "parameters": analysis.config.parameters,
            "relations": list(plan.relations),
            "status": status,
            "dashboards": self._dashboards(miroir, analysis),
        }

    def analyses(self) -> list[dict[str, Any]]:
        miroir = self.miroir()
        return [self.analysis_summary(miroir, a) for a in miroir.analyses]

    def analysis(self, analysis_id: str) -> dict[str, Any]:
        from src.control.analysis import find_analysis

        miroir = self.miroir()
        analysis = find_analysis(miroir, analysis_id)
        _, revision = self._raw_config()
        history = self.store.recent_operations(miroir.id, analysis_id=analysis.id)
        for operation in history:
            backend = operation["backend_run_id"]
            if backend is None and operation["parent_operation_id"]:
                backend = self.store.get_operation(
                    operation["parent_operation_id"]
                ).backend_run_id
            operation["run_url"] = self.run_link(miroir, backend)
        return {
            **self.analysis_summary(miroir, analysis),
            "operations": history,
            "connections": [
                {"id": c.config.id, "integration": c.integration.name}
                for c in miroir.connections
            ],
            "file_revision": revision,
        }

    def create_analysis(
        self,
        analysis_id: str,
        package: str,
        inputs: dict[str, str],
        expected_revision: str,
        timezone: str = "UTC",
    ) -> str:
        """Add an analysis linking connections to a package's roles explicitly."""
        raw = self._raw_for_edit(expected_revision)
        if any(a.get("id") == analysis_id for a in raw["analyses"]):
            from src.control.config import ConfigurationError

            raise ConfigurationError("An analysis with this ID already exists")
        raw["analyses"].append(
            {
                "id": analysis_id,
                "package": package,
                "inputs": {role: c for role, c in inputs.items() if c != ""},
                "timezone": timezone,
            }
        )
        self._write_config(raw, expected_revision)
        return analysis_id

    def update_analysis(
        self,
        analysis_id: str,
        values: dict[str, Any],
        expected_revision: str,
    ) -> None:
        """Change an analysis's timezone, parameters, or linked inputs."""
        raw = self._raw_for_edit(expected_revision)
        target = next((a for a in raw["analyses"] if a.get("id") == analysis_id), None)
        if target is None:
            raise OperationError("Unknown analysis")
        if "inputs" in values:
            if not isinstance(values["inputs"], dict):
                raise OperationError("Expected an inputs object")
            values = {
                **values,
                "inputs": {role: c for role, c in values["inputs"].items() if c != ""},
            }
        target.update(values)
        self._write_config(raw, expected_revision)

    def remove_analysis(self, analysis_id: str, expected_revision: str) -> None:
        """Remove the configuration entry; built tables and history are kept."""
        raw = self._raw_for_edit(expected_revision)
        if not any(a.get("id") == analysis_id for a in raw["analyses"]):
            raise OperationError("Unknown analysis")
        raw["analyses"] = [a for a in raw["analyses"] if a.get("id") != analysis_id]
        self._write_config(raw, expected_revision)

    def _raw_for_edit(self, expected_revision: str) -> dict[str, Any]:
        from src.control.config import ConfigurationConflict

        if not expected_revision:
            raise OperationError("Reload before saving")
        raw, revision = self._raw_config()
        if revision != expected_revision:
            raise ConfigurationConflict(
                "Configuration changed since you loaded it; reload before saving"
            )
        return raw

    def run_link(
        self, miroir: ResolvedMiroir, backend_run_id: str | None
    ) -> str | None:
        ui = miroir.links.prefect_ui
        if ui and backend_run_id:
            return f"{ui.rstrip('/')}/runs/flow-run/{backend_run_id}"
        return None

    def overview(self) -> dict[str, Any]:
        miroir = self.miroir()
        return {
            "miroir": miroir.id,
            "revision": miroir.revision,
            "connections": [self._summary(miroir, c) for c in miroir.connections],
            "analyses": [self.analysis_summary(miroir, a) for a in miroir.analyses],
        }

    def _summary(self, miroir: ResolvedMiroir, connection: ResolvedConnection) -> dict:
        from src.control.analysis import analyses_linking

        status = self.store.connection_status(miroir.id, connection.config.id)
        last = status["last_attempt"]
        if last is not None:
            last["run_url"] = self.run_link(miroir, last.get("backend_run_id"))
        applied = self.store.last_executed_revision(miroir.id, connection.config.id)
        return {
            **connection.summary(),
            "status": status,
            "analyses": [
                self.analysis_summary(miroir, a)
                for a in analyses_linking(miroir, connection.config.id)
            ],
            # Saved configuration vs the configuration its last execution used.
            "configuration": "never_run"
            if applied is None
            else "applied"
            if applied == connection.revision
            else "saved_not_applied",
            "can_sync": connection.can_sync,
            "sync_label": "Sync now"
            if connection.integration.fetch is not None
            else "Scan folder",
            "accepts_files": connection.integration.accepts_files,
            "delivery": self.delivery_status(connection.config.id, miroir),
            # The connector's formats; uploads and the receiving URL use the first.
            "formats": connection.integration.describe()["formats"],
            "title": connection.integration.title,
            "credentials": self._credentials(miroir, connection),
            "credential_status": self.store.credential_status(
                miroir.id, connection.config.id
            ),
        }

    def _credentials(
        self, miroir: ResolvedMiroir, connection: ResolvedConnection
    ) -> list[dict[str, Any]]:
        """Write-only view: where each credential lives and whether it is set."""
        stored = self.store.secret_metadata(miroir.id, connection.config.id)
        result = []
        for credential in connection.integration.credentials:
            reference = connection.config.credentials[credential.name]
            item: dict[str, Any] = {
                "name": credential.name,
                "label": credential.label,
                "help": credential.help,
                "provider": reference.provider,
            }
            if reference.provider == "miroir":
                item["set"] = credential.name in stored
                item["updated_at"] = stored.get(credential.name, {}).get("updated_at")
            else:
                item["external_key"] = reference.key
            result.append(item)
        return result

    def latest_request(
        self, connection_id: str, origin: str | None = None
    ) -> dict[str, Any] | None:
        """The newest sync or import requested for a connection, if any."""
        miroir = self.miroir()
        self._connection(miroir, connection_id)
        latest = self.store.recent_operations(
            miroir.id, connection_id, limit=1, requests_only=True, origin=origin
        )
        return latest[0] if latest else None

    def connection(self, connection_id: str) -> dict[str, Any]:
        miroir = self.miroir()
        connection = self._connection(miroir, connection_id)
        # Derive runs would push the loads off the list; they have one line.
        operations = self.store.recent_operations(
            miroir.id, connection_id, without_kind="derive"
        )
        artifacts = self.artifacts(connection_id, miroir)
        names = {artifact["id"]: artifact["original_name"] for artifact in artifacts}
        for operation in operations:
            operation["run_url"] = self.run_link(miroir, operation["backend_run_id"])
            operation["artifact_name"] = names.get(operation["artifact_id"])
        return {
            **self._summary(miroir, connection),
            "operations": operations,
            "artifacts": artifacts,
            "media": self._media_state(miroir, connection),
        }

    def _media_state(
        self, miroir: ResolvedMiroir, connection: ResolvedConnection
    ) -> dict[str, Any] | None:
        """Files waiting for thumbnails and the latest derive run, if any kind has
        thumbnails."""
        kinds = [k.name for k in connection.integration.media if k.profile]
        if not kinds or miroir.media is None:
            return None
        recent = self.store.recent_operations(
            miroir.id, connection.config.id, limit=10, kind="derive"
        )
        ran = next((o for o in recent if o["attempts"]), None)
        return {
            "waiting": self.store.media_queue.count_pending_media(
                miroir.id, connection.config.id, kinds
            ),
            "last_requested": recent[0]["created_at"] if recent else None,
            "last_attempt": ran["attempts"][-1] if ran else None,
        }

    def artifacts(
        self, connection_id: str, miroir: ResolvedMiroir | None = None
    ) -> list:
        miroir = miroir or self.miroir()
        self._connection(miroir, connection_id)
        return [
            {**artifact, "imports": self.store.artifact_imports(artifact["id"])}
            for artifact in reversed(
                self.store.list_artifacts(miroir.id, connection_id)
            )
        ]

    def request_sync(self, connection_id: str, origin: Any = "request") -> str:
        from src.control.runner import request_sync

        self.prepare_connection(connection_id)
        operation = request_sync(
            self.miroir(), connection_id, store=self.store, origin=origin
        )
        self._submit(operation.id)
        return operation.id

    def _submit(self, operation_id: str, prepare: str | None = None) -> None:
        """Hand a recorded operation to the executor, after making connection
        `prepare` executable when given. If either fails, close it with a
        `blocked` attempt so it does not look requested forever."""
        from src.control.runner import MAX_ERROR_LENGTH

        try:
            if prepare is not None:
                self.prepare_connection(prepare)
            self.executor.submit(operation_id)
        except Exception as error:
            attempt, _ = self.store.start_attempt(operation_id, "blocked")
            self.store.update_attempt(
                attempt,
                error_type="SubmitFailed",
                error_message=str(error)[:MAX_ERROR_LENGTH],
            )
            if isinstance(error, OperationError):
                raise
            log.exception("Submitting operation %s failed", operation_id)
            raise OperationError(f"Could not start the run: {error}") from error

    def submit_file(
        self,
        connection_id: str,
        path: Path,
        options: dict[str, Any] | None = None,
        *,
        import_now: bool = False,
        original_name: str | None = None,
        origin: Any = "request",
        input_format: str | None = None,
    ) -> dict[str, Any]:
        """Register one uploaded or received file, and optionally import it.

        `options` are the format's import options; received files take its
        defaults. `origin` is the operation origin ("webhook" for the URL).
        """
        from src.control.artifacts import submit_artifact
        from src.control.runner import AlreadyImported

        miroir = self.miroir()
        connection = self._connection(miroir, connection_id)
        try:
            file_format = connection.integration.format(input_format)
        except KeyError:
            raise OperationError("This integration does not accept that file") from None
        received: ArtifactOrigin = "webhook" if origin == "webhook" else "upload"
        artifact, created = submit_artifact(
            miroir,
            connection,
            path,
            options,
            store=self.store,
            root=self.artifact_root,
            original_name=original_name
            or (file_format.received_name if received == "webhook" else None),
            origin=received,
            input_format=file_format.id,
        )
        result: dict[str, Any] = {"artifact": artifact, "new": created}
        if import_now:
            try:
                result["operation_id"] = self.request_import(
                    connection_id, artifact["id"], origin=origin
                )
            except AlreadyImported as error:
                result["already_imported"] = error.operation_id
        return result

    def delivery_status(
        self, connection_id: str, miroir: ResolvedMiroir | None = None
    ) -> dict[str, Any]:
        miroir = miroir or self.miroir()
        connection = self._connection(miroir, connection_id)
        enabled = connection.integration.accepts_files
        stored = (
            self.store.delivery_token(miroir.id, connection_id) if enabled else None
        )
        return {
            "enabled": stored is not None,
            "updated_at": stored["created_at"].isoformat() if stored else None,
            "last_received_at": self.store.last_artifact_received(
                miroir.id, connection_id
            )
            if enabled
            else None,
            "collector": self.store.collector_status(miroir.id, connection_id),
        }

    def record_collector_report(
        self,
        connection_id: str,
        report: dict[str, Any],
        token: str | None = None,
        *,
        credential_id: str | None = None,
    ) -> bool:
        """Store a collector's report, already validated (`src.control.reports`).

        The delivery token is checked again as the report is written: False
        when it no longer verifies (the connection was removed meanwhile).
        """
        miroir = self.miroir()
        try:
            self._connection(miroir, connection_id)
        except OperationError:
            return False  # removed since the request was authorised
        return self.store.record_collector_report(
            miroir.id,
            connection_id,
            hashlib.sha256(token.encode()).hexdigest() if token is not None else None,
            report,
            credential_id=credential_id,
        )

    def deliveries(self) -> Iterator[tuple[str, dict[str, Any]]]:
        """Each connection's delivery status, collector included, for metrics."""
        miroir = self.miroir()
        for connection in miroir.connections:
            connection_id = connection.config.id
            yield connection_id, self.delivery_status(connection_id, miroir)

    def create_delivery_token(self, connection_id: str) -> str:
        miroir = self.miroir()
        connection = self._connection(miroir, connection_id)
        if not connection.integration.accepts_files:
            raise OperationError("Integration does not accept files")
        self.prepare_connection(connection_id)
        token = random_secrets.token_urlsafe(32)
        self.store.set_delivery_token(
            miroir.id, connection_id, hashlib.sha256(token.encode()).hexdigest()
        )
        return token

    def revoke_delivery_token(self, connection_id: str) -> None:
        miroir = self.miroir()
        self._connection(miroir, connection_id)
        self.store.revoke_delivery_token(miroir.id, connection_id)

    def accepts_delivery(self, connection_id: str) -> bool:
        try:
            connection = self._connection(self.miroir(), connection_id)
        except (ConfigurationError, OperationError):
            return False
        return connection.integration.accepts_files

    def check_credential(
        self, secret: str, kinds: tuple[str, ...]
    ) -> tuple[str, tuple[str, ...]] | None:
        try:
            miroir_id = self._credential_miroir_id()
        except ConfigurationError:
            return None
        row = self.store.check_credential(
            miroir_id, hashlib.sha256(secret.encode()).hexdigest(), kinds
        )
        return (row["id"], tuple(row["permissions"])) if row else None

    def active_credential(self, credential_id: str) -> tuple[str, ...] | None:
        try:
            miroir_id = self._credential_miroir_id()
        except ConfigurationError:
            return None
        row = self.store.active_credential(miroir_id, credential_id)
        return tuple(row["permissions"]) if row else None

    def touch_credential(self, credential_id: str) -> None:
        self.store.touch_credential(self._credential_miroir_id(), credential_id)

    def list_credentials(self) -> list[dict]:
        return self.store.list_credentials(self._credential_miroir_id())

    def revoke_credential(self, credential_id: str) -> None:
        if not self.store.revoke_credential(
            self._credential_miroir_id(), credential_id
        ):
            raise OperationError("Unknown credential")

    def _create_credential(
        self,
        miroir_id: str,
        name: str,
        kind: str,
        permissions: tuple[str, ...],
        expires_at: datetime | None,
    ) -> tuple[dict, str]:
        secret = random_secrets.token_urlsafe(32)
        row = self.store.create_credential(
            miroir_id,
            name=name,
            kind=kind,
            permissions=list(permissions),
            expires_at=expires_at,
            secret_hash=hashlib.sha256(secret.encode()).hexdigest(),
        )
        return row, secret

    def create_session(self, permissions: tuple[str, ...]) -> tuple[str, str] | None:
        try:
            miroir_id = self._credential_miroir_id()
        except ConfigurationError:
            return None
        row, secret = self._create_credential(
            miroir_id,
            "Browser session",
            "session",
            permissions,
            datetime.now(timezone.utc) + timedelta(days=30),
        )
        return row["id"], secret

    def create_credential(
        self,
        name: str,
        permissions: list[str],
        expires_at: datetime | None = None,
    ) -> dict:
        name = name.strip()
        if not name or len(name) > 128 or not name.isprintable():
            raise OperationError(
                "Credential name must be 1 to 128 printable characters"
            )
        if any(permission.startswith("deliver:") for permission in permissions):
            raise OperationError("Create delivery credentials from a connection's page")
        known = {"admin", "timeline:read", "metrics:read"}
        if not permissions or any(
            permission not in known for permission in permissions
        ):
            raise OperationError("Credential permissions must be known and nonempty")
        if expires_at is not None:
            if expires_at.utcoffset() is None:
                raise OperationError("Credential expiry must include a timezone")
            expires_at = expires_at.astimezone(timezone.utc)
        row, secret = self._create_credential(
            self._credential_miroir_id(),
            name,
            "token",
            tuple(dict.fromkeys(permissions)),
            expires_at,
        )
        return {**row, "secret": secret}

    def request_import(
        self,
        connection_id: str,
        artifact_id: str,
        replay: bool = False,
        origin: Any = "request",
    ) -> str:
        from src.control.runner import request_import

        self.prepare_connection(connection_id)
        operation = request_import(
            self.miroir(),
            connection_id,
            artifact_id,
            store=self.store,
            origin=origin,
            replay=replay,
        )
        self._submit(operation.id)
        return operation.id

    def request_models(self, analysis_id: str, full_refresh: bool = False) -> str:
        from src.control.analysis import find_analysis
        from src.control.runner import request_models

        miroir = self.miroir()
        # Rebuilds run through the first linked input's deployment (runner).
        linked = next(iter(find_analysis(miroir, analysis_id).inputs.values()))
        self.prepare_connection(linked.config.id)
        operation = request_models(
            miroir,
            analysis_id,
            store=self.store,
            origin="request",
            full_refresh=full_refresh,
        )
        self._submit(operation.id)
        return operation.id

    def configuration(self) -> dict[str, Any]:
        from src.control.config import ConfigurationError

        try:
            text = self.config_path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            text = ""
        try:
            load_miroir(self.config_path)
            error = None
        except ConfigurationError as problem:
            error = str(problem)
        return {
            "text": text,
            "file_revision": file_revision(self.config_path),
            "error": error,
        }

    def save_configuration(self, text: str, file_revision: str) -> ResolvedMiroir:
        return save_miroir(self.config_path, text, file_revision)

    # ---- Connections and credentials ------------------------------------------

    def integrations(self) -> list[dict[str, Any]]:
        from src.integrations.registry import INTEGRATIONS

        return [
            {
                **definition.describe(),
                # Every setting describes the source; delivery lives elsewhere.
                "connection_fields": list(definition.settings_model.model_fields),
            }
            for definition in INTEGRATIONS.values()
        ]

    def connection_settings(self, connection_id: str) -> dict[str, Any]:
        import json

        from src.control.config import parse_miroir

        raw, revision = self._raw_config()
        miroir = parse_miroir(json.dumps(raw))
        connection = self._connection(miroir, connection_id)
        definition = next(
            i for i in self.integrations() if i["name"] == connection.integration.name
        )
        return {
            "connection": self.connection(connection_id),
            "integration": definition,
            "values": connection.settings.model_dump(mode="json"),
            "selected_resources": connection.summary()["resources"],
            "folder_values": connection.config.folder.model_dump(mode="json")
            if connection.config.folder
            else None,
            "file_revision": revision,
        }

    def setup_method(self, integration: str, method: str = "") -> dict[str, Any]:
        definition = next(
            (i for i in self.integrations() if i["name"] == integration), None
        )
        if definition is None:
            raise OperationError("Unknown integration")
        methods = definition["delivery_methods"]
        selected = (
            next((m for m in methods if m["id"] == (method or methods[0]["id"])), None)
            if methods
            else None
        )
        if selected is None:
            raise OperationError(
                "This integration does not support that delivery method"
            )
        return dict(selected)

    def update_connection_settings(
        self, connection_id: str, settings: dict[str, Any], expected_revision: str
    ) -> None:
        with self._edit_connection(connection_id, expected_revision) as (target, _):
            updated = {**target["settings"], **settings}
            target["settings"] = {
                key: value for key, value in updated.items() if value is not None
            }

    def update_connection_resources(
        self, connection_id: str, resources: list[str] | None, expected_revision: str
    ) -> None:
        """Change selection only; dlt retains unselected resources' data and state."""
        with self._edit_connection(connection_id, expected_revision) as (
            target,
            connection,
        ):
            if connection.integration.fetch is None:
                raise OperationError("Only fetched resources can be selected")
            target["resources"] = resources

    def update_folder(
        self, connection_id: str, path: str | None, expected_revision: str
    ) -> None:
        """Set or clear the watched folder; other folder choices are kept."""
        with self._edit_connection(connection_id, expected_revision) as (
            target,
            connection,
        ):
            if path and not connection.integration.accepts_files:
                raise OperationError("This integration reads no files")
            target.get("settings", {}).pop("data_dir", None)
            if path:
                target["folder"] = {**target.get("folder", {}), "path": path}
            else:
                target.pop("folder", None)

    @contextmanager
    def _edit_connection(
        self, connection_id: str, expected_revision: str
    ) -> Iterator[tuple[dict[str, Any], ResolvedConnection]]:
        """Validate the edited snapshot and save with a final atomic revision check."""
        import json

        from src.control.config import ConfigurationConflict, parse_miroir

        if not expected_revision:
            raise OperationError("Reload settings before saving")
        raw, revision = self._raw_config()
        if revision != expected_revision:
            raise ConfigurationConflict(
                "Configuration changed; reload settings before saving"
            )
        connection = self._connection(parse_miroir(json.dumps(raw)), connection_id)
        target = next(c for c in raw["connections"] if c["id"] == connection_id)
        yield target, connection
        self._write_config(raw, expected_revision)

    def prepare_connection(self, connection_id: str) -> None:
        """Make this connection executable without applying other connections'
        drift. The media deployment, its derive runs' (no connection_id), counts
        as this connection's."""
        miroir = self.miroir()
        self._connection(miroir, connection_id)
        if self.orchestrator is None:
            return  # The local executor needs no deployment.
        try:
            changes = [
                change
                for change in self.orchestrator.plan(miroir)
                if change.get("connection_id") in (connection_id, None)
                and change["action"] in ("create", "update")
            ]
            if changes:
                self.orchestrator.apply(miroir, changes)
        except OperationError as error:
            raise OperationError(f"Your connection is saved. {error}") from error

    def _raw_config(self) -> tuple[dict[str, Any], str]:
        """The file as JSON in the current shape, and the revision of its bytes."""
        import json

        from src.control.config import upgrade_raw

        data = self.config_path.read_bytes()
        raw = json.loads(data)
        upgrade_raw(raw)  # edits are written back in the current shape
        return raw, hashlib.sha256(data).hexdigest()

    def _write_config(self, raw: dict[str, Any], revision: str) -> ResolvedMiroir:
        import json

        return save_miroir(self.config_path, json.dumps(raw, indent=2) + "\n", revision)

    def create_connection(
        self,
        integration: str,
        connection_id: str,
        settings: dict[str, Any],
        credentials: dict[str, str],
        *,
        delivery_method: str | None = None,
        folder_path: str | None = None,
        resources: list[str] | None = None,
    ) -> str:
        """Add a connection whose credentials are stored by the miroir.

        Validates the new configuration first, stores secrets, then saves the
        configuration; if saving fails, the just-stored secrets are removed.
        """
        import json

        from src.control.config import (
            ConfigurationError,
            default_analysis,
            parse_miroir,
        )
        from src.integrations.registry import INTEGRATIONS

        definition = INTEGRATIONS.get(integration)
        if definition is None:
            raise OperationError("Unknown integration")
        method = (
            self.setup_method(integration, delivery_method)
            if delivery_method is not None
            else None
        )
        if method is not None and method["id"] == "folder" and not folder_path:
            raise OperationError("Provide the server folder to watch")
        if folder_path and (method is None or method["id"] != "folder"):
            raise OperationError("A server folder belongs to the folder method")
        if set(credentials) != set(definition.credential_names):
            raise OperationError("Provide every credential the integration needs")
        secrets = self.secrets
        if credentials and secrets is None:
            raise SecretResolutionError(
                "Set MIROIR_SECRET_KEY to store credentials in the miroir"
            )
        raw, revision = self._raw_config()
        raw.setdefault("connections", []).append(
            {
                "id": connection_id,
                "integration": integration,
                "settings": settings,
                "credentials": {name: {"provider": "miroir"} for name in credentials},
                **({"resources": resources} if resources is not None else {}),
                **({"folder": {"path": folder_path}} if folder_path else {}),
            }
        )
        default = default_analysis(integration, connection_id)
        if default is not None and not any(
            a.get("id") == connection_id for a in raw["analyses"]
        ):
            raw["analyses"].append(default)
        miroir = parse_miroir(json.dumps(raw))  # validate before storing anything
        connection = self._connection(miroir, connection_id)
        if self.store.secret_metadata(miroir.id, connection_id):
            raise ConfigurationError("Secrets already exist for this connection ID")
        # A report in flight while a former connection of this ID was removed may
        # have landed after its cleanup; it does not belong to the new one.
        self.store.delete_collector_reports(miroir.id, connection_id)
        self.store.media_queue.delete_media_records(miroir.id, connection_id)
        try:
            for name, value in credentials.items():
                assert secrets is not None  # checked above
                secrets.put(connection, name, value)
            self._write_config(raw, revision)
        except BaseException:
            self.store.delete_secrets(miroir.id, connection_id)
            raise
        return connection_id

    def set_credential(self, connection_id: str, name: str, value: str) -> None:
        miroir = self.miroir()
        connection = self._connection(miroir, connection_id)
        reference = connection.config.credentials.get(name)
        if reference is None:
            raise OperationError("Unknown credential for this connection")
        if reference.provider != "miroir":
            raise OperationError(
                f"This credential comes from {reference.provider} ({reference.key}); "
                "change it there, or switch it to the miroir in the configuration"
            )
        if self.secrets is None:
            raise SecretResolutionError(
                "Set MIROIR_SECRET_KEY to store credentials in the miroir"
            )
        self.secrets.put(connection, name, value)

    def check_connection(self, connection_id: str) -> dict[str, Any]:
        """Run the integration's check and record the outcome."""
        from src.control.secrets import SecretKeyError
        from src.integrations.checks import CheckFailed
        from src.integrations.errors import IntegrationError

        miroir = self.miroir()
        connection = self._connection(miroir, connection_id)
        check = connection.integration.check
        ok, rejected = False, False
        credentials: dict[str, str] = {}
        try:
            credentials = self.resolver()(connection)
            messages = [check(connection.settings, credentials)] if check else []
            if connection.config.folder is not None:
                messages.append(_check_folder(connection))
            elif not check and connection.integration.accepts_files:
                messages.append("Ready to receive files; upload one to verify it")
            message = "; ".join(messages) or "No check available"
            ok = True
        except (SecretResolutionError, SecretKeyError) as error:
            message = str(error)
        except (CheckFailed, IntegrationError) as error:
            message, rejected = str(error), error.rejected
        except Exception as error:  # noqa: BLE001 - recorded as a failed check
            # Type only: the message may carry a credential until redacted below.
            log.warning("Check of %s failed: %s", connection_id, type(error).__name__)
            message = f"The check could not complete ({type(error).__name__}): {error}"
        for value in sorted(credentials.values(), key=len, reverse=True):
            message = message.replace(value, "***")
        self.store.record_check(miroir.id, connection_id, ok, rejected, message)
        return {"ok": ok, "rejected": rejected, "message": message}

    def remove_connection(self, connection_id: str) -> None:
        """Remove the configuration entry and its stored secrets.

        Loaded data, artifacts, and history are kept: purging them is separate.
        """
        from src.control.analysis import analyses_linking

        miroir = self.miroir()
        self._connection(miroir, connection_id)
        linking = analyses_linking(miroir, connection_id)
        # Its own default analysis goes with it; others must be unlinked first.
        connection = self._connection(miroir, connection_id)
        own = {
            a.id
            for a in linking
            if a.id == connection_id
            and len(a.inputs) == 1
            and a.package.id == connection.integration.analysis
        }
        others = [a.id for a in linking if a.id not in own]
        if others:
            raise OperationError(
                f"Unlink this connection from {', '.join(others)} before removing it"
            )
        raw, revision = self._raw_config()
        raw["connections"] = [
            c for c in raw["connections"] if c.get("id") != connection_id
        ]
        raw["analyses"] = [a for a in raw["analyses"] if a.get("id") not in own]
        self._write_config(raw, revision)
        self.store.delete_secrets(miroir.id, connection_id)
        self.store.revoke_delivery_token(miroir.id, connection_id)
        self.store.delete_collector_reports(miroir.id, connection_id)
        self.store.media_queue.delete_media_records(miroir.id, connection_id)

    # ---- Orchestrator -------------------------------------------------------------

    def _orchestrator(self) -> Orchestrator:
        if self.orchestrator is None:
            raise OperationError(
                "No orchestrator configured: set deployment.work_pool in the"
                " configuration"
            )
        return self.orchestrator

    def deployments_plan(self) -> list[dict[str, Any]]:
        return list(self._orchestrator().plan(self.miroir()))

    def deployments_apply(self) -> list[dict[str, Any]]:
        miroir = self.miroir()
        orchestrator = self._orchestrator()
        changes = orchestrator.plan(miroir)
        orchestrator.apply(miroir, changes)
        return list(changes)

    def refresh(self) -> list[dict[str, Any]]:
        """Close requests that never got a run, then reconcile unverified runs
        with the orchestrator."""
        from datetime import datetime, timezone

        orchestrator = self._orchestrator()
        miroir = self.miroir()
        before = datetime.now(timezone.utc) - NEVER_STARTED_AFTER
        closed = self.store.close_never_started(miroir.id, before)
        return closed + list(orchestrator.observe(miroir))


def _check_folder(connection: ResolvedConnection) -> str:
    """A watched folder must be readable; matching files are counted, not read."""
    import os

    from src.integrations.checks import CheckFailed

    folder = connection.config.folder
    assert folder is not None and folder.pattern is not None
    root = Path(folder.path)
    if not root.is_dir():
        raise CheckFailed("The watched folder does not exist on this machine")
    if not os.access(root, os.R_OK | os.X_OK):
        raise CheckFailed("The watched folder is not readable")
    count = sum(1 for path in root.glob(folder.pattern) if path.is_file())
    return f"Watched folder is readable; {count} file(s) match {folder.pattern}"

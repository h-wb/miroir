"""HTTP API and web interface over the shared miroir services: the control
plane's admin part, mounted into the web shell (`src.web.shell`, package split,
step 8), which checks the admin token and the session for it.

Automatic exports use connection-scoped, receive-only bearer tokens rather than
the administrator token. `create_app` serves this part alone; `serve` composes
it with the viewer (`src.cli.compose`).
"""

import json
import os
import re
import tempfile
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Depends, FastAPI, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.concurrency import run_in_threadpool

from src.control.config import ConfigurationConflict, ConfigurationError
from src.control.credentials import expiry_in_days
from src.control.operations import OrchestratorUnavailable
from src.control.reports import (
    INVALID_REPORT,
    MAX_REPORT_BYTES,
    InvalidReport,
    parse_report,
)
from src.control.secrets import SecretKeyError, SecretResolutionError
from src.control.service import MiroirService
from src.integrations.validation import InvalidArtifact
from src.kernel.errors import OperationError
from src.kernel.models import StrictModel
from src.kernel.permissions import ADMIN, DELIVER, METRICS_READ, grantable
from src.web.metrics import render_metrics
from src.web.navigation import LINKS
from src.web.shell import Part, Shell
from src.web.shell.auth import Caller, requires

DEFAULT_MAX_UPLOAD = 512 * 1024 * 1024
CHUNK = 1024 * 1024
MULTIPART_SLACK = 1024 * 1024  # form fields and part headers around the file
MAX_MEDIA_BODY = 1024 * 1024
MEDIA_POST_PATH = re.compile(
    r"/api/connections/[a-z][a-z0-9_]{0,23}/media/(uploads|confirm)"
)
METRICS_CONTENT_TYPE = "text/plain; version=0.0.4"
METRICS_TOKEN_REUSED = (
    "MIROIR_METRICS_TOKEN must differ from MIROIR_API_TOKEN: "
    "a scraper must not hold the admin token"
)
TEMPLATES_DIR = Path(__file__).parent / "templates"
# Query parameters of the upload API that are not import options.
UPLOAD_PARAMETERS = {"import", "name", "format"}

# Fixed messages for redirects: nothing user-supplied is reflected from the URL.
NOTICES = {
    "sync_requested": "Sync requested.",
    "models_requested": "Analysis rebuild requested.",
    "import_requested": "Import requested.",
    "submitted": "File stored.",
    "duplicate": "This exact file was already stored; nothing new was saved.",
    "already_imported": "Already imported with the current parser; use replay to load it again.",
    "saved": "Configuration saved. It applies to operations requested from now on.",
    "created": "Connection added.",
    "credential_saved": "Credential saved.",
    "checked": "Connection checked; see the credentials status below.",
    "removed": "Connection removed. Its secrets were deleted; loaded data and files were kept.",
    "applied": "Deployments applied: the configuration and Prefect now agree.",
    "delivery_revoked": "Automatic delivery token revoked. File uploads remain available.",
    "analysis_created": "Analysis added. It builds after its inputs next load; rebuild to build it now.",
    "analysis_removed": "Analysis removed. Its built tables were kept.",
}


class UploadTooLarge(ValueError):
    pass


def error_status(error: Exception) -> int:
    """HTTP status of a product error. 503 asks clients to retry later."""
    from src.control.runner import AlreadyImported

    if isinstance(error, (ConfigurationConflict, AlreadyImported)):
        return 409
    if isinstance(error, UploadTooLarge):
        return 413
    # Services may re-raise an outage with context (`raise ... from`).
    cause: BaseException | None = error
    while cause is not None:
        if isinstance(cause, OrchestratorUnavailable):
            return 503
        cause = cause.__cause__
    return 400


async def json_body(request: Request) -> Any:
    try:
        return await request.json()
    except ValueError:  # also UnicodeDecodeError
        raise OperationError("The request body must be valid JSON") from None


def resource_selection(value: Any) -> list[str] | None:
    """Shape validation at the transport boundary; config validates resource IDs."""
    if value is None:
        return None
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise OperationError("Resources must be a list of names or null")
    return value


def create_app(
    service: MiroirService,
    token: str,
    max_upload_bytes: int = DEFAULT_MAX_UPLOAD,
    metrics_token: str | None = None,
) -> FastAPI:
    """The admin part alone in a shell of its own: no viewer routes or links.

    `metrics_token` is the built-in scraper credential, if configured.
    """
    if metrics_token is not None and metrics_token == token:
        raise ValueError(METRICS_TOKEN_REUSED)
    shell = Shell(token, credentials=service.credentials, metrics_token=metrics_token)
    mount_admin(shell, service, max_upload_bytes)
    return shell.finish()


class CredentialInput(StrictModel):
    name: str
    permissions: list[str]
    expires_at: str | None = None


def mount_admin(
    shell: Shell,
    service: MiroirService,
    max_upload_bytes: int = DEFAULT_MAX_UPLOAD,
) -> None:
    """Mount the control plane's API and pages into the shell."""
    app = shell.app
    page = shell.page
    templates = shell.templates
    shell.mount(
        Part(
            templates=TEMPLATES_DIR,
            links=lambda: LINKS,
            notices=NOTICES,
        )
    )

    @app.middleware("http")
    async def limit_body(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        if request.method == "POST" and MEDIA_POST_PATH.fullmatch(request.url.path):
            return await call_next(request)
        # A multipart upload is spooled to disk before its handler can check it.
        declared = request.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > max_upload_bytes + MULTIPART_SLACK:
            message = f"Upload exceeds {max_upload_bytes} bytes"
            return JSONResponse({"error": message}, status_code=413)
        return await call_next(request)

    async def known_error(request: Request, error: Exception) -> Response:
        status = error_status(error)
        if request.url.path.startswith("/api/"):
            return JSONResponse({"error": str(error)}, status_code=status)
        return templates.TemplateResponse(
            request, "error.html", {"message": str(error)}, status_code=status
        )

    # AlreadyImported and ConfigurationConflict are subclasses of these.
    for kind in (
        ConfigurationError,
        OperationError,
        InvalidArtifact,
        UploadTooLarge,
        SecretResolutionError,
        SecretKeyError,
    ):
        app.add_exception_handler(kind, known_error)

    async def save_stream(chunks: AsyncIterator[bytes], directory: Path) -> Path:
        directory.mkdir(parents=True, exist_ok=True)
        handle, name = tempfile.mkstemp(dir=directory, prefix=".upload-")
        size = 0
        try:
            with os.fdopen(handle, "wb") as target:
                async for chunk in chunks:
                    size += len(chunk)
                    if size > max_upload_bytes:
                        raise UploadTooLarge(f"Upload exceeds {max_upload_bytes} bytes")
                    target.write(chunk)
        except BaseException:
            os.unlink(name)
            raise
        return Path(name)

    async def upload_chunks(upload: UploadFile) -> AsyncIterator[bytes]:
        while chunk := await upload.read(CHUNK):
            yield chunk

    def submit(
        connection_id: str,
        path: Path,
        options: dict[str, str],
        import_now: bool,
        name: str,
        input_format: str | None = None,
    ) -> dict:
        try:
            return service.submit_file(
                connection_id,
                path,
                options,
                import_now=import_now,
                original_name=name,
                input_format=input_format,
            )
        finally:
            path.unlink(missing_ok=True)

    staging = service.artifact_root / ".uploads"

    # ---- JSON API -------------------------------------------------------------

    @app.get("/healthz")
    def healthz() -> dict:
        return {"ok": True}

    class NotAccepting(Exception):
        pass

    @app.exception_handler(NotAccepting)
    async def not_accepting(request: Request, error: Exception) -> Response:
        # As a wrong token: a sender learns nothing of the connection.
        return JSONResponse({"error": "unauthorized"}, status_code=401)

    def accepting_files(connection_id: str) -> None:
        if not service.accepts_delivery(connection_id):
            raise NotAccepting

    admin = APIRouter(dependencies=[requires(ADMIN)])
    # The permission first: a sender without it learns nothing of the connection.
    delivery = APIRouter(dependencies=[requires(DELIVER), Depends(accepting_files)])

    def credentials_page(request: Request, secret: str | None = None) -> HTMLResponse:
        now = datetime.now(timezone.utc)
        records = service.credentials.records()
        for record in records:
            expiry = record["expires_at"]
            record["active"] = not record["revoked_at"] and (
                expiry is None or datetime.fromisoformat(expiry) > now
            )
        response = page(
            request,
            "credentials.html",
            credentials=records,
            secret=secret,
            permissions=grantable(),
        )
        response.headers["Cache-Control"] = "no-store"
        return response

    @admin.get("/credentials", response_class=HTMLResponse)
    def show_credentials(request: Request) -> HTMLResponse:
        return credentials_page(request)

    @admin.post("/credentials", response_class=HTMLResponse)
    def create_page_credential(
        request: Request,
        name: str = Form(),
        permissions: Annotated[list[str] | None, Form()] = None,
        expires_days: str = Form(""),
    ) -> HTMLResponse:
        try:
            days = int(expires_days) if expires_days.strip() else None
        except ValueError:
            raise OperationError(
                "Credential expiry must be a whole number of days"
            ) from None
        created = service.credentials.create(
            name, permissions or [], expiry_in_days(days)
        )
        return credentials_page(request, secret=created["secret"])

    @admin.post("/credentials/{id}/revoke")
    def revoke_page_credential(caller: Caller, id: str) -> Response:
        service.credentials.revoke(id)
        target = "/login" if caller.id == id else "/credentials"
        return RedirectResponse(target, status_code=303)

    @admin.get("/api/credentials")
    def list_credentials() -> list[dict]:
        return service.credentials.records()

    @admin.post("/api/credentials", status_code=201)
    def create_credential(payload: CredentialInput) -> JSONResponse:
        try:
            expires_at = (
                datetime.fromisoformat(payload.expires_at)
                if payload.expires_at is not None
                else None
            )
        except ValueError:
            raise OperationError(
                "Credential expiry must be an ISO 8601 date and time"
            ) from None
        return JSONResponse(
            service.credentials.create(payload.name, payload.permissions, expires_at),
            status_code=201,
            headers={"Cache-Control": "no-store"},
        )

    @admin.post("/api/credentials/{id}/revoke", status_code=204)
    def revoke_credential(id: str) -> Response:
        service.credentials.revoke(id)
        return Response(status_code=204)

    @admin.get("/api/overview")
    def api_overview() -> dict:
        return service.overview()

    @admin.get("/api/connections/{connection_id}")
    def api_connection(connection_id: str) -> dict:
        return service.connection(connection_id)

    @admin.post("/api/connections/{connection_id}/sync", status_code=202)
    def api_sync(connection_id: str) -> dict:
        return {"operation_id": service.request_sync(connection_id)}

    @admin.get("/api/packages")
    def api_packages() -> list:
        return service.packages()

    @admin.get("/api/analyses")
    def api_analyses() -> list:
        return service.analyses()

    @admin.get("/api/analyses/{analysis_id}")
    def api_analysis(analysis_id: str) -> dict:
        return service.analysis(analysis_id)

    @admin.post("/api/analyses", status_code=201)
    async def api_create_analysis(request: Request) -> dict:
        body = await json_body(request)
        if not isinstance(body, dict) or not isinstance(body.get("inputs"), dict):
            raise OperationError("Expected {id, package, inputs, timezone}")
        analysis_id = service.create_analysis(
            str(body.get("id", "")),
            str(body.get("package", "")),
            body["inputs"],
            request.headers.get("if-match", "").strip('"'),
            timezone=str(body.get("timezone", "UTC")),
        )
        return {"id": analysis_id}

    @admin.put("/api/analyses/{analysis_id}")
    async def api_update_analysis(request: Request, analysis_id: str) -> dict:
        values = await json_body(request)
        allowed = {"timezone", "parameters", "inputs", "dashboards"}
        if not isinstance(values, dict) or set(values) - allowed:
            raise OperationError(f"Expected an object with {sorted(allowed)}")
        service.update_analysis(
            analysis_id, values, request.headers.get("if-match", "").strip('"')
        )
        return {"saved": True}

    @admin.post("/api/analyses/{analysis_id}/models", status_code=202)
    def api_models(analysis_id: str, full_refresh: bool = False) -> dict:
        return {
            "operation_id": service.request_models(
                analysis_id, full_refresh=full_refresh
            )
        }

    @admin.delete("/api/analyses/{analysis_id}", status_code=204)
    def api_remove_analysis(request: Request, analysis_id: str) -> Response:
        service.remove_analysis(
            analysis_id, request.headers.get("if-match", "").strip('"')
        )
        return Response(status_code=204)

    @admin.post("/api/connections/{connection_id}/artifacts")
    async def api_upload(
        request: Request,
        connection_id: str,
        name: str = "upload",
    ) -> JSONResponse:
        """Store the raw request body as one file (e.g. a Health Auto Export POST).

        `?import=true` also requests its import. `name` is only a label and
        `format` picks one of the integration's formats. Every other query
        parameter is an import option of that format (e.g. `?role=historical`).
        """
        import_now = request.query_params.get("import", "").lower() in (
            "1",
            "true",
            "yes",
        )
        options = {
            key: value
            for key, value in request.query_params.items()
            if key not in UPLOAD_PARAMETERS
        }
        path = await save_stream(request.stream(), staging)
        result = await run_in_threadpool(
            submit,
            connection_id,
            path,
            options,
            import_now,
            name,
            request.query_params.get("format"),
        )
        return JSONResponse(result, status_code=201 if result["new"] else 200)

    @delivery.post("/api/connections/{connection_id}/receive")
    async def receive(request: Request, connection_id: str) -> JSONResponse:
        path = await save_stream(request.stream(), staging)
        try:
            result = await run_in_threadpool(
                service.submit_file,
                connection_id,
                path,
                # Received files take the format's default import options.
                import_now=True,
                origin="webhook",
                input_format=request.query_params.get("format"),
            )
        finally:
            path.unlink(missing_ok=True)
        # Receive-only clients get a receipt, never internal storage paths/history.
        receipt = {"artifact_id": result["artifact"]["id"], "new": result["new"]}
        for field in ("operation_id", "already_imported"):
            if field in result:
                receipt[field] = result[field]
        return JSONResponse(receipt, status_code=201 if result["new"] else 200)

    async def deliver_media(
        request: Request,
        connection_id: str,
        operation: Callable[[str, str, object], list[dict[str, Any]]],
    ) -> Response:
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > MAX_MEDIA_BODY:
                raise UploadTooLarge(f"Media request exceeds {MAX_MEDIA_BODY} bytes")
            body.extend(chunk)
        try:
            payload = json.loads(body)
        except (ValueError, RecursionError):
            raise OperationError("The request body must be valid JSON") from None
        if (
            not isinstance(payload, dict)
            or payload.keys() != {"kind", "objects"}
            or not isinstance(payload["kind"], str)
        ):
            raise OperationError("The media request must contain a kind and objects")
        results = await run_in_threadpool(
            operation, connection_id, payload["kind"], payload["objects"]
        )
        return Response(json.dumps({"objects": results}), media_type="application/json")

    @delivery.post("/api/connections/{connection_id}/media/uploads")
    async def media_uploads(request: Request, connection_id: str) -> Response:
        return await deliver_media(
            request, connection_id, service.request_media_uploads
        )

    @delivery.post("/api/connections/{connection_id}/media/confirm")
    async def media_confirm(request: Request, connection_id: str) -> Response:
        return await deliver_media(request, connection_id, service.confirm_media)

    @delivery.post("/api/connections/{connection_id}/report", status_code=204)
    async def report(request: Request, connection_id: str, caller: Caller) -> Response:
        """A collector's account of one run (decision 039): stored, never answered."""
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > MAX_REPORT_BYTES:
                raise UploadTooLarge(f"Report exceeds {MAX_REPORT_BYTES} bytes")
            body.extend(chunk)
        try:
            parsed = parse_report(bytes(body))
        except InvalidReport:
            return JSONResponse({"error": INVALID_REPORT}, status_code=422)
        stored = await run_in_threadpool(
            service.record_collector_report,
            connection_id,
            parsed,
            credential_id=caller.id,
        )
        if not stored:
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        return Response(status_code=204)

    @app.get("/metrics", dependencies=[requires(METRICS_READ)])
    def metrics() -> Response:
        # Set as is: Starlette would append a charset to a text media type.
        return Response(
            render_metrics(service.deliveries()),
            headers={"Content-Type": METRICS_CONTENT_TYPE},
        )

    @admin.post("/api/connections/{connection_id}/delivery-token", status_code=201)
    def create_delivery_token(connection_id: str) -> JSONResponse:
        return JSONResponse(
            {"token": service.create_delivery_token(connection_id)},
            status_code=201,
            headers={"Cache-Control": "no-store"},
        )

    @admin.delete("/api/connections/{connection_id}/delivery-token", status_code=204)
    def revoke_delivery_token(connection_id: str) -> Response:
        service.revoke_delivery_token(connection_id)
        return Response(status_code=204)

    @admin.post(
        "/api/connections/{connection_id}/artifacts/{artifact_id}/import",
        status_code=202,
    )
    def api_import(connection_id: str, artifact_id: str, replay: bool = False) -> dict:
        return {
            "operation_id": service.request_import(connection_id, artifact_id, replay)
        }

    @admin.get("/api/integrations")
    def api_integrations() -> list:
        return service.integrations()

    @admin.post("/api/connections", status_code=201)
    async def api_create_connection(request: Request) -> dict:
        """Body: {"integration", "id", "settings": {...}, "credentials": {name: value}}."""
        body = await json_body(request)
        if not isinstance(body, dict):
            raise OperationError("Expected a JSON object")
        connection_id = service.create_connection(
            str(body.get("integration", "")),
            str(body.get("id", "")),
            body.get("settings") or {},
            body.get("credentials") or {},
            delivery_method=body.get("delivery_method"),
            resources=resource_selection(body.get("resources")),
        )
        check = await run_in_threadpool(service.check_connection, connection_id)
        return {"id": connection_id, "check": check}

    @admin.put("/api/connections/{connection_id}/settings")
    async def api_save_connection_settings(
        request: Request, connection_id: str
    ) -> dict:
        settings = await json_body(request)
        if not isinstance(settings, dict):
            raise OperationError("Expected a settings object")
        service.update_connection_settings(
            connection_id, settings, request.headers.get("if-match", "").strip('"')
        )
        check = await run_in_threadpool(service.check_connection, connection_id)
        return {"saved": True, "check": check}

    @admin.put("/api/connections/{connection_id}/resources")
    async def api_save_connection_resources(
        request: Request, connection_id: str
    ) -> dict:
        body = await json_body(request)
        if not isinstance(body, dict) or "resources" not in body:
            raise OperationError("Expected an object with resources")
        service.update_connection_resources(
            connection_id,
            resource_selection(body["resources"]),
            request.headers.get("if-match", "").strip('"'),
        )
        return {"saved": True}

    @admin.post("/api/connections/{connection_id}/prepare")
    def api_prepare_connection(connection_id: str) -> dict:
        service.prepare_connection(connection_id)
        return {"ready": True}

    @admin.put("/api/connections/{connection_id}/credentials/{name}", status_code=204)
    async def api_set_credential(
        request: Request, connection_id: str, name: str
    ) -> Response:
        """Body: {"value": "..."}. The value is never returned by any endpoint."""
        body = await json_body(request)
        value = body.get("value") if isinstance(body, dict) else None
        if not isinstance(value, str):
            raise OperationError('Expected {"value": "..."}')
        service.set_credential(connection_id, name, value)
        return Response(status_code=204)

    @admin.post("/api/connections/{connection_id}/check")
    def api_check(connection_id: str) -> dict:
        return service.check_connection(connection_id)

    @admin.delete("/api/connections/{connection_id}", status_code=204)
    def api_remove(connection_id: str) -> Response:
        service.remove_connection(connection_id)
        return Response(status_code=204)

    @admin.post("/api/refresh")
    def api_refresh() -> list:
        return service.refresh()

    @admin.get("/api/deployments/plan")
    def api_deployments_plan() -> list:
        return service.deployments_plan()

    @admin.post("/api/deployments/apply")
    def api_deployments_apply() -> list:
        return service.deployments_apply()

    @admin.post("/deployments/apply")
    def apply_deployments() -> Response:
        service.deployments_apply()
        return RedirectResponse("/?notice=applied", status_code=303)

    @admin.get("/api/config")
    def api_config() -> dict:
        return service.configuration()

    @admin.put("/api/config")
    async def api_save_config(request: Request) -> dict:
        expected = request.headers.get("if-match", "").strip('"')
        if not expected:
            raise OperationError(
                "If-Match with the file_revision you edited is required"
            )
        try:
            text = (await request.body()).decode("utf-8")
        except UnicodeDecodeError:
            raise OperationError("The configuration must be UTF-8 text") from None
        miroir = service.save_configuration(text, expected)
        return {"saved": True, "revision": miroir.revision}

    # ---- Web interface ---------------------------------------------------------

    from src.web.analyses import analysis_pages
    from src.web.connections import connection_pages

    app.include_router(connection_pages(service, page), dependencies=[requires(ADMIN)])
    app.include_router(analysis_pages(service, page), dependencies=[requires(ADMIN)])

    @admin.get("/", response_class=HTMLResponse)
    def overview(request: Request) -> HTMLResponse:
        data = service.overview()
        refresh = any(_in_flight(c["status"]) for c in data["connections"])
        return page(request, "overview.html", overview=data, refresh=refresh)

    @admin.get("/connections/{connection_id}", response_class=HTMLResponse)
    def connection(request: Request, connection_id: str) -> HTMLResponse:
        data = service.connection(connection_id)
        return page(
            request,
            "connection.html",
            c=data,
            receive_path=f"/api/connections/{connection_id}/receive",
            refresh=_in_flight(data["status"]),
        )

    def back(connection_id: str, notice: str) -> RedirectResponse:
        return RedirectResponse(
            f"/connections/{connection_id}?notice={notice}", status_code=303
        )

    @admin.post("/connections/{connection_id}/sync")
    def sync(connection_id: str) -> Response:
        service.request_sync(connection_id)
        return back(connection_id, "sync_requested")

    @admin.post("/connections/{connection_id}/upload")
    async def upload(
        request: Request,
        connection_id: str,
        file: UploadFile,
        import_now: bool = Form(False),
    ) -> Response:
        form = await request.form()
        options = {
            key.removeprefix("option."): str(value)
            for key, value in form.items()
            if key.startswith("option.")
        }
        path = await save_stream(upload_chunks(file), staging)
        result = await run_in_threadpool(
            submit,
            connection_id,
            path,
            options,
            import_now,
            file.filename or "upload",
            str(form.get("format") or "") or None,
        )
        if result.get("already_imported"):
            return back(connection_id, "already_imported")
        if result.get("operation_id"):
            return back(connection_id, "import_requested")
        return back(connection_id, "submitted" if result["new"] else "duplicate")

    @admin.post("/connections/{connection_id}/artifacts/{artifact_id}/import")
    def import_(
        connection_id: str, artifact_id: str, replay: bool = Form(False)
    ) -> Response:
        from src.control.runner import AlreadyImported

        try:
            service.request_import(connection_id, artifact_id, replay)
        except AlreadyImported:
            return back(connection_id, "already_imported")
        return back(connection_id, "import_requested")

    @admin.get("/config", response_class=HTMLResponse)
    def config_form(request: Request) -> HTMLResponse:
        return page(request, "config.html", config=service.configuration(), error=None)

    @admin.post("/config", response_model=None)
    def save_config(
        request: Request, text: str = Form(), file_revision: str = Form()
    ) -> Response:
        try:
            service.save_configuration(text, file_revision)
        except ConfigurationError as error:
            # Keep the edit on screen; a conflict also shows the file's current text.
            current = service.configuration()
            return templates.TemplateResponse(
                request,
                "config.html",
                {
                    "config": {**current, "text": text},
                    "current_text": current["text"]
                    if isinstance(error, ConfigurationConflict)
                    else None,
                    "error": str(error),
                    "notice": None,
                },
                status_code=409 if isinstance(error, ConfigurationConflict) else 400,
            )
        return RedirectResponse("/config?notice=saved", status_code=303)

    app.include_router(admin)
    app.include_router(delivery)


def _in_flight(status: dict) -> bool:
    """Refresh the page while something is requested or running."""
    last = status["last_attempt"]
    return bool(
        status["requested_not_started"]
        or (
            last
            and (
                last["ingestion"] == "running"
                or last["transformation"] in ("pending", "running")
            )
        )
    )

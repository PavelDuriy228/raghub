import json
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from time import perf_counter
from typing import Annotated

from fastapi import Depends, FastAPI, File, Header, Query as Param, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.security import APIKeyHeader
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool

from .config import YANDEX_CALLBACK_PATH, Settings
from .connectors import MAX_FILE_BYTES, ConnectorError, connector_config, uploaded_document
from .yandex_oauth import CONSENT_TTL, YANDEX_SESSION_COOKIE, MAX_SESSION_TTL, SESSION_COOKIE_PATH, YandexOAuth
from .hub import Hub
from .mcp import handle_mcp
from .models import (
    AccessCheckInput, AccessCheckResult, AnswerQuery, AnswerResult, DocumentResult, FeedbackInput, GrantInput, PrincipalInput, Query,
    RuleInput, RuleTest, ScheduleInput, SearchResult, SourceCheckInput, SourceInput, SourceSummary, SyncInput,
)
from .scheduler import Scheduler
from .policy import HubError, Session, require_role
from .redaction import RedactionError
from .telemetry import RequestAudit, request_audit

STATIC = Path(__file__).with_name("static")
MAX_BODY = 26 * 1024 * 1024
KEY_HEADER = APIKeyHeader(name="X-API-Key", auto_error=False)
PREFIX = "/api/v1"


def create_app(settings: Settings | None = None, *, model_transport=None, connector_transport=None, oauth_transport=None):
    settings = settings or Settings.from_env()
    hub = Hub(settings, model_transport=model_transport, connector_transport=connector_transport)
    yandex = YandexOAuth(settings, transport=oauth_transport)
    scheduler = Scheduler(hub)

    @asynccontextmanager
    async def lifespan(app):
        await run_in_threadpool(hub.initialize)
        yield

    app = FastAPI(
        title="RAG Hub", version="0.1.0", docs_url=None, redoc_url=None, lifespan=lifespan,
        max_body_size=MAX_BODY,
        description="Поиск и RAG по корпоративным источникам с проверкой прав и маскированием.",
    )
    app.state.hub = hub
    app.state.scheduler = scheduler

    @app.middleware("http")
    async def guard(request, call_next):
        origin = request.headers.get("origin")
        if origin and origin != f"{request.url.scheme}://{request.url.netloc}":
            return JSONResponse({"detail": "Недопустимый Origin."}, 403)
        length = request.headers.get("content-length")
        if length and (not length.isdecimal() or len(length) > 10 or int(length) > MAX_BODY):
            return JSONResponse({"detail": "Превышен допустимый размер запроса."}, 413)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; base-uri 'none'; frame-ancestors 'none'; object-src 'none'; form-action 'self'"
        )
        if not request.url.path.startswith("/assets/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.middleware("http")
    async def audit_api(request, call_next):
        path = request.url.path
        if not (path.startswith(PREFIX + "/") or path == "/mcp"):
            return await call_next(request)
        started = perf_counter()
        event = RequestAudit()
        token = request_audit.set(event)
        status = 500
        try:
            response = await call_next(request)
            status = response.status_code
            return response
        finally:
            request_audit.reset(token)
            if not event.recorded:
                # Only the static route name is recorded, never the URL, request body or OAuth code.
                name = getattr(request.scope.get("route"), "name", "unknown")
                session = getattr(request.state, "session", None)
                outcome = "ok" if status < 400 else "denied" if status in {401, 403} else "error"
                decisions = []
                if session and path.startswith(PREFIX + "/admin/") and status < 400:
                    decisions = [{"decision": "allow", "reason": "role_allowed", "rule": "management-role"}]
                await run_in_threadpool(hub.telemetry.record, "api." + name, session, started=started,
                                        outcome=outcome, decisions=decisions)

    @app.exception_handler(HubError)
    async def hub_error(request, error):
        session = getattr(request.state, "session", None)
        if session and error.status == 403:
            await run_in_threadpool(hub.telemetry.record, "authorization", session, outcome="denied", decisions=[{
                "decision": "deny", "reason": "role_forbidden", "rule": "management-role",
            }])
        return JSONResponse({"detail": error.detail}, error.status)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, error):
        return JSONResponse({"detail": "Проверьте обязательные поля, формат и размер данных."}, 422)

    @app.exception_handler(RedactionError)
    async def redaction_error(request, error):
        return JSONResponse({"detail": str(error)}, 422)

    def identity(
        request: Request,
        api_key: Annotated[str | None, Depends(KEY_HEADER)] = None,
        x_user_key: Annotated[str, Header(description="Ключ пользователя при запросе от имени агента")] = "",
        x_client_id: Annotated[str, Header(max_length=120, description="Идентификатор приложения-клиента для аудита")] = "",
    ):
        bearer = request.headers.get("authorization", "")
        if not api_key and bearer.lower().startswith("bearer "):
            api_key = bearer[7:]
        session = hub.login(api_key or "", x_user_key)
        with hub.db.connect() as connection:
            client_id = hub.redactor(connection).apply(x_client_id, "request.client_id").text
        session = replace(session, client_id=client_id)
        request.state.session = session
        return session

    Current = Annotated[Session, Depends(identity)]

    def yandex_browser_id(request):
        return request.cookies.get(YANDEX_SESSION_COOKIE, "")

    def source_token(request, session, source_id, token):
        with hub.db.connect() as connection:
            source = hub.source_for_management(connection, session, source_id)
        if source["kind"] == "yandex_disk" and not token and not json.loads(source["config"]).get("fixture"):
            if all(value.startswith("https://") for value in json.loads(source["config"])["document_ids"]):
                return ""
            return yandex.access_token(session.actor.id, yandex_browser_id(request))
        return token

    @app.get("/health", tags=["Система"])
    def health():
        with hub.db.connect() as connection:
            connection.execute("SELECT 1 FROM meta LIMIT 1").fetchone()
        return {"status": "ok"}

    @app.get(PREFIX + "/demo", include_in_schema=False)
    def demo_status():
        if settings.demo:
            from .demo import public_presets

            return {"enabled": True, "presets": public_presets()}
        return {"enabled": False, "presets": []}

    @app.get(PREFIX + "/me", tags=["Знания"], summary="Текущая роль и пользователь")
    def me(session: Current):
        return hub.identity(session)

    @app.get(PREFIX + "/sources", response_model=list[SourceSummary], tags=["Знания"], summary="Доступные источники")
    def sources(session: Current):
        return hub.sources(session)

    @app.get(PREFIX + "/catalog", tags=["Знания"], summary="Каталог доступных документов")
    def catalog(session: Current):
        return hub.catalog(session)

    @app.get(PREFIX + "/documents/{document_id}", response_model=DocumentResult, tags=["Знания"], summary="Текст и версии документа")
    def document(document_id: str, session: Current, version: Annotated[int | None, Param(ge=1)] = None):
        return hub.document(session, document_id, version=version)

    @app.post(PREFIX + "/search", response_model=SearchResult, tags=["Знания"], summary="Гибридный поиск фрагментов")
    def search(data: Query, session: Current):
        return hub.retrieval(session, data)

    @app.post(PREFIX + "/answer", response_model=AnswerResult, tags=["Знания"], summary="Ответ с цитатами")
    def answer(data: AnswerQuery, session: Current):
        return hub.retrieval(session, data, answer=True)

    @app.post(PREFIX + "/answers/{request_id}/feedback", status_code=204, tags=["Знания"], summary="Оценка ответа")
    def feedback(request_id: str, data: FeedbackInput, session: Current):
        hub.feedback(session, request_id, data)
        return Response(status_code=204)

    @app.get(PREFIX + "/admin/sources", response_model=list[SourceSummary], tags=["Источники"])
    def managed_sources(session: Current):
        return hub.sources(session, management=True)

    @app.post(PREFIX + "/admin/sources", response_model=SourceSummary, status_code=201, tags=["Источники"])
    def create_source(data: SourceInput, session: Current):
        return hub.create_source(session, data)

    @app.post(PREFIX + "/admin/sources/check", tags=["Источники"])
    def check_config(data: SourceCheckInput, request: Request, session: Current):
        require_role(session, "admin", "owner")
        if data.kind == "yandex_disk" and not data.token:
            try:
                config = connector_config(data)
            except ConnectorError as error:
                raise HubError(422, str(error)) from None
            if all(value.startswith("https://") for value in config["document_ids"]):
                return hub.check_config(session, data)
            token = yandex.access_token(session.actor.id, yandex_browser_id(request))
            data = data.model_copy(update={"token": token})
        return hub.check_config(session, data)

    @app.post(PREFIX + "/admin/sources/{source_id}/check", tags=["Источники"])
    def check(source_id: str, data: SyncInput, request: Request, session: Current):
        return hub.check_source(session, source_id, source_token(request, session, source_id, data.token))

    @app.post(PREFIX + "/admin/sources/{source_id}/sync", tags=["Источники"])
    def sync(source_id: str, data: SyncInput, request: Request, session: Current):
        return hub.sync(session, source_id, source_token(request, session, source_id, data.token))

    @app.put(PREFIX + "/admin/sources/{source_id}/schedule", tags=["Источники"], summary="Расписание проверки источника и обновления индекса")
    def schedule(source_id: str, data: ScheduleInput, session: Current):
        return scheduler.configure(session, source_id, data)

    @app.get(PREFIX + "/admin/yandex/status", tags=["Яндекс Диск"])
    def yandex_status(request: Request, session: Current):
        require_role(session, "admin", "owner")
        return yandex.status(session.actor.id, yandex_browser_id(request))

    @app.post(PREFIX + "/admin/yandex/authorize", tags=["Яндекс Диск"])
    def yandex_authorize(request: Request, session: Current):
        require_role(session, "admin", "owner")
        url, browser_id = yandex.start(
            session.actor.id, yandex_browser_id(request), f"{request.url.scheme}://{request.url.netloc}",
        )
        response = JSONResponse({"authorization_url": url})
        response.set_cookie(
            YANDEX_SESSION_COOKIE, browser_id, max_age=MAX_SESSION_TTL + CONSENT_TTL, path=SESSION_COOKIE_PATH,
            httponly=True, samesite="lax", secure=request.url.scheme == "https",
        )
        return response

    @app.get(YANDEX_CALLBACK_PATH, include_in_schema=False)
    def yandex_callback(request: Request):
        params = request.query_params
        connected = yandex.complete(
            params.get("state", ""), yandex_browser_id(request), params.get("code", ""), "error" in params,
        )
        return RedirectResponse(PREFIX + "/admin/yandex/result?connected=" + str(int(connected)), status_code=303)

    @app.get(PREFIX + "/admin/yandex/result", include_in_schema=False)
    def yandex_result(connected: str = "0"):
        title = "Яндекс подключён" if connected == "1" else "Яндекс не подключён"
        text = (
            "Вернитесь в окно RAG Hub и выберите файлы."
            if connected == "1" else "Вернитесь в окно RAG Hub и повторите вход."
        )
        return HTMLResponse(
            f"""<!doctype html><html lang="ru"><head><meta charset="utf-8">
            <meta name="viewport" content="width=device-width, initial-scale=1">
            <link rel="stylesheet" href="/assets/styles.css"><title>{title}</title></head>
            <body><main class="content"><section class="panel panel-pad stack">
            <h1>{title}</h1><p>{text}</p></section></main></body></html>"""
        )

    @app.delete(PREFIX + "/admin/yandex/connection", status_code=204, tags=["Яндекс Диск"])
    def yandex_disconnect(request: Request, session: Current):
        require_role(session, "admin", "owner")
        yandex.disconnect(session.actor.id, yandex_browser_id(request))
        return Response(status_code=204)

    @app.get(PREFIX + "/admin/yandex/files", tags=["Яндекс Диск"])
    def yandex_files(request: Request, session: Current, search: Annotated[str, Param(max_length=100)] = "",
                     offset: Annotated[int, Param(ge=0, le=1_000_000)] = 0):
        require_role(session, "admin", "owner")
        token = yandex.access_token(session.actor.id, yandex_browser_id(request))
        return hub.disk_files(session, token, search.strip(), offset)

    @app.post(PREFIX + "/admin/sources/{source_id}/upload", tags=["Источники"])
    def upload(source_id: str, files: Annotated[list[UploadFile], File()], session: Current):
        with hub.db.connect() as connection:
            source = hub.source_for_management(connection, session, source_id)
        if source["kind"] != "upload" or not 1 <= len(files) <= 5:
            raise HubError(422, "Выберите файловый источник и от 1 до 5 файлов.")
        try:
            documents = [uploaded_document(file.filename or "", file.file.read(MAX_FILE_BYTES + 1)) for file in files]
        except ConnectorError as error:
            raise HubError(422, str(error)) from None
        return hub.sync(session, source_id, uploads=documents)

    @app.get(PREFIX + "/admin/access", tags=["Права доступа"])
    def access(session: Current):
        return hub.access(session)

    @app.put(PREFIX + "/admin/access", status_code=204, tags=["Права доступа"])
    def grant(data: GrantInput, session: Current):
        hub.put_grant(session, data)
        return Response(status_code=204)

    @app.post(PREFIX + "/admin/access/check", response_model=AccessCheckResult, tags=["Права доступа"])
    def check_access(data: AccessCheckInput, session: Current):
        return hub.check_access(session, data)

    @app.post(PREFIX + "/admin/principals", status_code=201, tags=["Права доступа"])
    def principal(data: PrincipalInput, session: Current):
        return hub.create_principal(session, data)

    @app.delete(PREFIX + "/admin/principals/{principal_id}", status_code=204, tags=["Права доступа"])
    def revoke(principal_id: str, session: Current):
        hub.revoke_principal(session, principal_id)
        return Response(status_code=204)

    @app.get(PREFIX + "/admin/rules", tags=["Маскирование"])
    def rules(session: Current):
        return hub.rules(session)

    @app.post(PREFIX + "/admin/rules/test", tags=["Маскирование"])
    def test_rule(data: RuleTest, session: Current):
        return hub.test_rule(session, data)

    @app.post(PREFIX + "/admin/rules", status_code=201, tags=["Маскирование"])
    def create_rule(data: RuleInput, session: Current):
        return hub.save_rule(session, None, data)

    @app.put(PREFIX + "/admin/rules/{rule_id}", tags=["Маскирование"])
    def update_rule(rule_id: str, data: RuleInput, session: Current):
        return hub.save_rule(session, rule_id, data)

    @app.get(PREFIX + "/admin/dashboard", tags=["Мониторинг"])
    def dashboard(session: Current, days: Annotated[int, Param(ge=1, le=30)] = 7):
        return hub.dashboard(session, days)

    @app.get(PREFIX + "/admin/audit", tags=["Мониторинг"])
    def audit(session: Current, limit: Annotated[int, Param(ge=1, le=250)] = 60):
        return hub.audit(session, limit)

    @app.post("/mcp", include_in_schema=False)
    async def mcp(request: Request, session: Current):
        return await handle_mcp(request, hub, session)

    app.mount("/assets", StaticFiles(directory=STATIC, check_dir=False), name="assets")

    @app.get("/", include_in_schema=False)
    @app.get("/docs", include_in_schema=False)
    def homepage():
        return FileResponse(STATIC / "index.html")

    return app


app = create_app()

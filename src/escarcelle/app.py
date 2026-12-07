"""Application FastAPI : API REST, dashboard et tâches de fond dans un seul processus."""

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from escarcelle import __version__, homeos_announce
from escarcelle.api.routes import agents, app_update, files, imports, reports, resources, system
from escarcelle.config import Settings
from escarcelle.db.seed import seed
from escarcelle.db.session import Database, migrate
from escarcelle.jobs.apk_mirror import mirror_loop
from escarcelle.jobs.autopay import autopay_loop
from escarcelle.jobs.backup import scheduler
from escarcelle.web import routes as web

log = logging.getLogger("escarcelle")


def prepare(settings: Settings) -> Database:
    """Dossiers, migrations, données initiales : idempotent, appelé à chaque démarrage."""
    settings.ensure_dirs()
    database = Database(settings.database_path)
    migrate(database.engine)
    with database.session() as session:
        if seed(session):
            log.info("base initialisée : foyer et lignes de budget par défaut créés")
    return database


def announce(settings: Settings) -> None:
    """Annonce Escarcelle au portail homeOS. Ne lève jamais (cf. homeos_announce)."""
    public = settings.public_url.rstrip("/") if settings.public_url else None
    homeos_announce.announce(
        "budget_central",
        "Escarcelle",
        port=settings.port,
        url=public,
        health_url=f"{public}/health" if public else None,
        description="Budget partagé du foyer",
        category="finance",
        icon="wallet",
        order=10,
        version=__version__,
        mqtt_host=settings.mqtt_host,
        mqtt_port=settings.mqtt_port,
        mqtt_username=settings.mqtt_username,
        mqtt_password=settings.mqtt_password,
    )


def create_app(settings: Settings | None = None, *, background: bool = True) -> FastAPI:
    settings = settings or Settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app.state.database = prepare(settings)
        tasks = []
        if background and settings.backup_enabled:
            tasks.append(asyncio.create_task(scheduler(settings)))
        if background:
            tasks.append(asyncio.create_task(autopay_loop(app.state.database, settings)))
        if background and settings.apk_mirror_enabled:
            tasks.append(asyncio.create_task(mirror_loop(settings)))
        if background and settings.mqtt_host:
            announce(settings)
        log.info("Escarcelle %s prêt sur le port %d", __version__, settings.port)
        try:
            yield
        finally:
            # Publie "stopped" (attente bornée à 2 s) hors de la boucle d'événements.
            await asyncio.to_thread(homeos_announce.stop_all)
            for task in tasks:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            app.state.database.engine.dispose()

    app = FastAPI(
        title="Escarcelle",
        version=__version__,
        description="Budget partagé du foyer — brique homeOS. Montants en centimes.",
        docs_url="/api/docs",
        redoc_url=None,
        openapi_url="/api/openapi.json",
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.include_router(system.router, prefix="/api/v1")
    # Calculs avant le CRUD : /goals/progress ne doit pas être pris pour /goals/{id}.
    app.include_router(reports.router, prefix="/api/v1")
    app.include_router(resources.router, prefix="/api/v1")
    app.include_router(files.router, prefix="/api/v1")
    app.include_router(imports.router, prefix="/api/v1")
    app.include_router(agents.router, prefix="/api/v1")
    app.include_router(app_update.router, prefix="/api/v1")
    # /health à la racine aussi : HEALTHCHECK Docker et supervision homeOS.
    app.add_api_route("/health", system.health, methods=["GET"], include_in_schema=False)
    app.include_router(web.open_router)
    app.include_router(web.router)
    app.mount("/static", StaticFiles(directory=Path(web.__file__).parent / "static"), name="static")
    return app

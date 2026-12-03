"""Sauvegardes à chaud (ADR-015) : base + pièces jointes dans une archive datée.

La copie passe par l'API de sauvegarde de SQLite, cohérente même pendant une écriture
(une simple copie du fichier .db pourrait ne pas l'être en mode WAL).

Rétention : la plus récente de chacun des `keep_daily` derniers jours, plus la plus récente
de chacune des `keep_weekly` semaines précédentes ; le reste est supprimé.
"""

import asyncio
import logging
import sqlite3
import tarfile
import tempfile
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from escarcelle.config import Settings

log = logging.getLogger(__name__)
PREFIX = "escarcelle-"
SUFFIX = ".tar.gz"
DB_NAME = "escarcelle.db"


def create_backup(settings: Settings, now: datetime | None = None) -> Path:
    now = now or datetime.now(UTC)
    settings.backups_dir.mkdir(parents=True, exist_ok=True)
    target = settings.backups_dir / f"{PREFIX}{now:%Y%m%d-%H%M%S}{SUFFIX}"
    with tempfile.TemporaryDirectory(dir=settings.backups_dir) as tmp:
        snapshot = Path(tmp) / DB_NAME
        source = sqlite3.connect(settings.database_path)
        try:
            dest = sqlite3.connect(snapshot)
            with dest:
                source.backup(dest)
            dest.close()
        finally:
            source.close()
        partial = target.with_suffix(".part")
        with tarfile.open(partial, "w:gz") as archive:
            archive.add(snapshot, arcname=DB_NAME)
            if settings.attachments_dir.is_dir():
                archive.add(settings.attachments_dir, arcname="attachments")
        partial.chmod(0o600)  # tout le budget est dedans : lisible par le seul propriétaire
        partial.replace(target)
    log.info("sauvegarde créée : %s", target.name)
    return target


def _stamp(path: Path) -> datetime | None:
    try:
        return datetime.strptime(path.name[len(PREFIX) : -len(SUFFIX)], "%Y%m%d-%H%M%S")
    except ValueError:
        return None


def prune(settings: Settings) -> list[Path]:
    """Applique la rétention ; renvoie les archives supprimées."""
    archives = sorted(
        (
            (stamp, p)
            for p in settings.backups_dir.glob(f"{PREFIX}*{SUFFIX}")
            if (stamp := _stamp(p))
        ),
        reverse=True,  # plus récentes d'abord
    )
    keep: set[Path] = set()
    kept_days: set[date] = set()
    kept_weeks: set[tuple[int, int]] = set()
    weekly = 0
    for stamp, path in archives:
        day = stamp.date()
        week = (day.isocalendar().year, day.isocalendar().week)
        if day in kept_days:
            continue  # une plus récente du même jour est déjà gardée
        if len(kept_days) < settings.backup_keep_daily:
            kept_days.add(day)
            kept_weeks.add(week)  # semaine déjà représentée par une quotidienne
            keep.add(path)
        elif week not in kept_weeks and weekly < settings.backup_keep_weekly:
            kept_weeks.add(week)
            weekly += 1
            keep.add(path)
    removed = [p for _, p in archives if p not in keep]
    for path in removed:
        path.unlink(missing_ok=True)
    return removed


def restore(settings: Settings, archive: Path) -> None:
    """Remplace la base et les pièces jointes par le contenu d'une archive.

    Serveur arrêté uniquement. L'état courant est d'abord mis de côté (*.avant-restauration).
    """
    with tarfile.open(archive, "r:gz") as tar:
        names = tar.getnames()
        if DB_NAME not in names:
            raise ValueError(f"{archive.name} ne contient pas {DB_NAME}")
        stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
        for path in (settings.database_path, settings.attachments_dir):
            if path.exists():
                path.rename(path.with_name(f"{path.name}.avant-restauration-{stamp}"))
        for suffix in ("-wal", "-shm"):
            Path(f"{settings.database_path}{suffix}").unlink(missing_ok=True)
        tar.extractall(settings.data_dir, filter="data")


def seconds_until(hour: int, now: datetime) -> float:
    target = now.replace(hour=hour, minute=0, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return (target - now).total_seconds()


async def scheduler(settings: Settings) -> None:
    """Boucle de fond : une sauvegarde par jour à `backup_hour`, heure du foyer."""
    while True:
        await asyncio.sleep(seconds_until(settings.backup_hour, datetime.now(settings.tz)))
        try:
            await asyncio.to_thread(create_backup, settings)
            removed = await asyncio.to_thread(prune, settings)
            if removed:
                log.info("rétention : %d archive(s) supprimée(s)", len(removed))
        except Exception:
            log.exception("échec de la sauvegarde planifiée")

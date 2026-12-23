"""Ligne de commande : `escarcelle serve | pair | backup | restore | migrate`.

Dans le conteneur : `docker exec homeos-escarcelle escarcelle pair` affiche un code
d'appairage sans passer par le dashboard.
"""

import argparse
import logging
import sys
from pathlib import Path

from escarcelle import __version__
from escarcelle.config import load_settings
from escarcelle.homeos_config import ConfigError


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="escarcelle", description="Serveur Escarcelle")
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("serve", help="lancer le serveur (API + dashboard)")
    sub.add_parser("pair", help="afficher un code d'appairage à 6 chiffres")
    sub.add_parser("migrate", help="appliquer les migrations et initialiser la base")
    sub.add_parser("backup", help="créer une sauvegarde maintenant")
    restore = sub.add_parser("restore", help="restaurer une sauvegarde (serveur arrêté)")
    restore.add_argument("archive", type=Path)
    args = parser.parse_args(argv)

    try:
        settings = load_settings()
    except ConfigError as exc:
        # Message clair (chemin de la clé) plutôt qu'une trace Python : le portail le
        # montre tel quel dans les journaux du service.
        print(f"Escarcelle ne démarre pas : {exc}", file=sys.stderr)
        return 2
    logging.basicConfig(
        level=settings.log_level.upper(), format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    if settings.log_level != "debug":
        logging.getLogger("alembic").setLevel(logging.WARNING)

    if args.command == "serve":
        import uvicorn

        from escarcelle.app import create_app

        uvicorn.run(
            create_app(settings),
            host=settings.host,
            port=settings.port,
            log_level=settings.log_level,
            proxy_headers=True,
            forwarded_allow_ips="*",
        )
        return 0

    from escarcelle.app import prepare

    if args.command == "restore":
        from escarcelle.jobs.backup import restore as do_restore

        do_restore(settings, args.archive)
        prepare(settings)
        print(f"Restauré depuis {args.archive}")
        return 0

    database = prepare(settings)
    if args.command == "pair":
        from escarcelle.services.pairing import create_code

        with database.session() as session:
            new = create_code(session)
        expires = new.expires_at.astimezone(settings.tz)
        print(f"Code d'appairage : {new.code} (valable jusqu'à {expires:%H:%M})")
    elif args.command == "backup":
        from escarcelle.jobs.backup import create_backup, prune

        print(f"Sauvegarde : {create_backup(settings)}")
        for removed in prune(settings):
            print(f"Supprimée (rétention) : {removed.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

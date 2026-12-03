"""PatchDeck entrypoint."""
from __future__ import annotations

import logging
import os
import shlex
import signal
import sys
import threading

from .api import Api, AppContext, create_server
from .config import APP_NAME, VERSION, Config
from .db import Database
from .jobs import JobRunner
from .patcher import MorpheCli
from .pipeline import Pipeline
from .providers import ProviderManager
from .scheduler import Scheduler
from .sources import SourceManager
from .telegram import TelegramClient
from .util import iso


def setup_logging() -> None:
    level = os.environ.get("PATCHDECK_LOG_LEVEL", "INFO").upper()
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S%z",
    )


def main() -> int:
    setup_logging()
    log = logging.getLogger("patchdeck")
    cfg = Config.from_env()
    db = Database(cfg.db_path)
    db.init()
    if db.get_setting("java_opts", "").strip():
        cfg.java_opts = shlex.split(db.get_setting("java_opts", ""))

    cli = MorpheCli(cfg)
    sources = SourceManager(cfg, db, cli)
    providers = ProviderManager(cfg, db)
    telegram = TelegramClient(cfg, db)
    pipeline = Pipeline(cfg, db, sources, providers, cli, telegram)
    if pipeline.keystore:
        db.set_setting("keystore_sha256", pipeline.keystore.sha256)
        if not db.get_setting("keystore_created_at", ""):
            db.set_setting("keystore_created_at", iso())
    if pipeline.cli_version and pipeline.cli_version != "unknown":
        db.set_setting("cli_version", pipeline.cli_version)
    if not db.get_setting("timezone", ""):
        db.set_setting("timezone", cfg.timezone)

    runner = JobRunner(cfg, db, pipeline)
    runner.start()
    scheduler = Scheduler(db, runner)
    # Set PATCHDECK_SCHEDULER=0 while staging a migration; the API stays up but
    # no automatic builds run until the operator enables it.
    if os.environ.get("PATCHDECK_SCHEDULER", "1").strip().lower() not in {"0", "false", "no", "off"}:
        scheduler.start()
    else:
        log.warning("Scheduler disabled by PATCHDECK_SCHEDULER=0")
    ctx = AppContext(
        cfg=cfg,
        db=db,
        cli=cli,
        sources=sources,
        providers=providers,
        telegram=telegram,
        pipeline=pipeline,
        runner=runner,
        scheduler=scheduler,
    )
    api = Api(ctx)
    server = create_server(api)

    def stop(signum, frame):
        log.info("Received signal %s, shutting down", signum)
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    log.info("%s %s listening on %s:%s", APP_NAME, VERSION, cfg.bind, cfg.port)
    log.info("Data directory: %s", cfg.data_dir)
    log.info("API token file: %s (read it on the host; it is never printed here)", cfg.token_path)
    log.info("Morphe CLI: %s (version %s)", cfg.cli_jar, pipeline.cli_version or "unknown")
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        scheduler.stop()
        runner.stop()
        server.server_close()
        log.info("Stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())

import argparse
import logging
import os
import sys

import uvicorn

from .agents.llm import LLM
from .api.app import create_app
from .core.config import AppConfig
from .db import Database
from .engine import Engine
from .knowledge.store import Knowledge, local_embedder


def load_knowledge(db: Database, configs: list[AppConfig]) -> Knowledge | None:
    if not any(c.ai.enabled for c in configs):
        return None
    try:
        knowledge = Knowledge(db, local_embedder())
        for c in configs:
            if c.ai.enabled and c.ai.runbooks:
                knowledge.load_runbooks(c.app, c.directory / c.ai.runbooks)
        return knowledge
    except Exception:
        logging.exception("Runbook search is off: the search model or the runbooks could not be loaded")
        return None


def main() -> None:
    p = argparse.ArgumentParser(prog="opsverity")
    p.add_argument("configs", nargs="+", help="opsverity.yaml files of the apps to watch")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8400)
    args = p.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    url, password = os.environ.get("OPSVERITY_DATABASE_URL"), os.environ.get("OPSVERITY_PASSWORD")
    if not url or not password:
        sys.exit("Set OPSVERITY_DATABASE_URL and OPSVERITY_PASSWORD, or use scripts/start.sh")
    db = Database(url)
    configs = [AppConfig.load(c) for c in args.configs]
    llm = LLM.from_env(os.environ)
    for name in ("GROQ_API_KEY", "OPSVERITY_LLM_KEY"):
        os.environ.pop(name, None)  # the docker commands we start do not need it
    engine = Engine(db, configs, llm=llm, knowledge=load_knowledge(db, configs) if llm else None)
    uvicorn.run(create_app(db, password, engine), host=args.host, port=args.port, log_level="warning")


main()

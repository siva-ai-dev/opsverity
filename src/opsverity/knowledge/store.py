"""Runbook search. It joins two rankings: similar meaning (pgvector) and matching words (full-text search)."""

import hashlib
import os
import re
from collections.abc import Callable
from pathlib import Path

from ..db import Database

MODEL = "BAAI/bge-small-en-v1.5"  # 384 numbers per text; runs on the CPU


def local_embedder() -> Callable[[list[str]], list[list[float]]]:
    """The model is downloaded once and then runs on this machine."""
    from fastembed import TextEmbedding

    folder = os.environ.get("OPSVERITY_MODEL_DIR") or str(Path.home() / ".cache" / "opsverity" / "models")
    model = TextEmbedding(MODEL, cache_dir=folder, threads=2)
    return lambda texts: [v.tolist() for v in model.embed(texts)]


def split(text: str) -> list[tuple[str, str]]:
    """One part per '## ' heading, named after the page and the heading."""
    page = re.match(r"# (.+)", text)
    parts = []
    for block in re.split(r"(?m)^(?=## )", text):
        heading = re.match(r"## (.+)", block)
        body = re.sub(r"\A#+ .+\n", "", block).strip()
        if body:
            parts.append((": ".join(m[1].strip() for m in (page, heading) if m) or "Notes", body))
    return parts


class Knowledge:
    def __init__(self, db: Database, embed: Callable[[list[str]], list[list[float]]]):
        self.db, self.embed = db, embed

    def _save(self, app: str, source: str, parts: list[tuple[str, str]]) -> None:
        version = hashlib.sha256(repr(parts).encode()).hexdigest()
        old = self.db.one("SELECT version FROM knowledge WHERE app=%s AND source=%s LIMIT 1", app, source)
        if not parts or (old and old["version"] == version):
            return
        vectors = self.embed([f"{title}\n{body}" for title, body in parts])
        with self.db.pool.connection() as c, c.transaction():
            c.execute("DELETE FROM knowledge WHERE app=%s AND source=%s", (app, source))
            for (title, body), v in zip(parts, vectors, strict=True):
                c.execute(
                    """INSERT INTO knowledge (app, source, version, title, content, embedding)
                             VALUES (%s,%s,%s,%s,%s,%s::vector)""",
                    (app, source, version, title, body, str(v)),
                )

    def load_runbooks(self, app: str, folder: Path) -> int:
        files = sorted(folder.glob("*.md"))
        names = [f"runbook:{f.name}" for f in files]
        self.db.run(
            "DELETE FROM knowledge WHERE app=%s AND source LIKE 'runbook:%%' AND NOT source = ANY(%s)",
            app,
            names,
        )
        for f, name in zip(files, names, strict=True):
            self._save(app, name, split(f.read_text()))
        return len(files)

    def remember(self, app: str, incident: int, title: str, cause: str | None, outcome: str) -> None:
        """Later incidents can find what worked in this one."""
        self._save(
            app,
            f"incident:{incident}",
            [(f"Past incident #{incident}", f"{title}\nCause: {cause or 'unknown'}\n{outcome}")],
        )

    def search(self, app: str, query: str, limit: int = 3) -> list[dict]:
        vector = str(self.embed([query])[0])
        return self.db.all(
            """
            WITH meaning AS (
              SELECT id, row_number() OVER (ORDER BY embedding <=> %s::vector) AS place
              FROM knowledge WHERE app=%s ORDER BY place LIMIT 10),
            wanted AS (SELECT replace(plainto_tsquery('english', %s)::text, '&', '|')::tsquery AS q),
            words AS (
              SELECT id, row_number() OVER (ORDER BY ts_rank(words, q) DESC, id) AS place
              FROM knowledge, wanted WHERE app=%s AND words @@ q ORDER BY place LIMIT 10)
            SELECT k.title, k.content, k.source,
                   coalesce(1.0/(60+meaning.place),0) + coalesce(1.0/(60+words.place),0) AS score
            FROM knowledge k LEFT JOIN meaning USING (id) LEFT JOIN words USING (id)
            WHERE meaning.id IS NOT NULL OR words.id IS NOT NULL
            ORDER BY score DESC, k.id LIMIT %s""",
            vector,
            app,
            query,
            app,
            limit,
        )

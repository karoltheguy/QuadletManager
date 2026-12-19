"""Reusable quadlet fragments, one quadlet section each, shared by all users (#576).

Not the `templates` table: that holds whole starter files per quadlet type.
"""

import aiosqlite

from core.database import get_db_connection

SECTIONS = (
    "Unit", "Service", "Install", "Container", "Pod", "Volume",
    "Network", "Kube", "Image", "Build", "Quadlet",
)

SEED_NAME = "Traefik labels"
# ${n:placeholder} marks a blank to fill in, as in Monaco snippets.
SEED_CONTENT = (
    "Label=traefik.enable=true\n"
    "Label=traefik.http.routers.${1:name}.rule=Host(`${2:example.com}`)\n"
    "Label=traefik.http.routers.${1:name}.entrypoints=${3:websecure}\n"
    "Label=traefik.http.services.${1:name}.loadbalancer.server.port=${4:8080}\n"
)


class SnippetError(ValueError):
    """A snippet write that the caller must fix, with the HTTP status that says why."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def _check_section(section: str):
    if section not in SECTIONS:
        raise SnippetError(400, f"Unknown section {section!r}; expected one of: {', '.join(SECTIONS)}.")


def _duplicate(name: str) -> SnippetError:
    return SnippetError(409, f"A snippet named {name!r} already exists.")


async def list_snippets() -> list[dict]:
    async with get_db_connection() as db:
        async with db.execute("SELECT id, name, section, content FROM snippets ORDER BY section, name") as cur:
            rows = await cur.fetchall()
    return [{"id": r[0], "name": r[1], "section": r[2], "content": r[3]} for r in rows]


async def create_snippet(name: str, section: str, content: str) -> int:
    _check_section(section)
    async with get_db_connection() as db:
        try:
            cur = await db.execute(
                "INSERT INTO snippets (name, section, content) VALUES (?, ?, ?)", (name, section, content)
            )
        except aiosqlite.IntegrityError:
            raise _duplicate(name) from None
        await db.commit()
        return cur.lastrowid


async def update_snippet(snippet_id: int, name: str, section: str, content: str):
    _check_section(section)
    async with get_db_connection() as db:
        try:
            cur = await db.execute(
                "UPDATE snippets SET name = ?, section = ?, content = ? WHERE id = ?",
                (name, section, content, snippet_id),
            )
        except aiosqlite.IntegrityError:
            raise _duplicate(name) from None
        if cur.rowcount == 0:
            raise SnippetError(404, "Snippet not found.")
        await db.commit()


async def delete_snippet(snippet_id: int):
    async with get_db_connection() as db:
        cur = await db.execute("DELETE FROM snippets WHERE id = ?", (snippet_id,))
        if cur.rowcount == 0:
            raise SnippetError(404, "Snippet not found.")
        await db.commit()

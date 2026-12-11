"""Channels for videos (e.g. YouTube downloads): one row per channel, plus every name it is known by.

A video's channel name can come from a channel plugin, the .nfo's <studio>, its folder or the library, and the
same channel can turn up under slightly different names (another spelling, a folder named "Name [UC…]", a
channel that renamed itself). Every such name is an alias pointing at one channel, so they all count together.
YouTube's own channel id is kept when it is known (from a folder name like "Name [UCxxxx]") and wins over the
name, so a renamed channel stays one channel.

Statistics group videos by items.series_id and show items.series_name; both are kept in step with this table,
so the rest of the add-on needs no joins. All functions take a connection and expect the caller to hold
db._lock (or to be setting up the database).
"""
import difflib
import json
import sqlite3
from typing import Optional, Tuple

from jellyfin import channel_id, channel_name

SCHEMA = """
CREATE TABLE IF NOT EXISTS channels (
    channel_id TEXT PRIMARY KEY,
    name       TEXT NOT NULL,      -- shown everywhere; can be renamed in the UI
    youtube_id TEXT UNIQUE,        -- UCxxxx, when a folder name told us
    renamed    INTEGER NOT NULL DEFAULT 0
);

-- every name a channel is known by, normalised (see key()), including its own
CREATE TABLE IF NOT EXISTS channel_aliases (
    alias      TEXT PRIMARY KEY,
    channel_id TEXT NOT NULL
);

-- pairs someone said are different channels, so they are not suggested again (a < b)
CREATE TABLE IF NOT EXISTS channel_not_same (
    a TEXT NOT NULL,
    b TEXT NOT NULL,
    PRIMARY KEY (a, b)
);
"""


class ChannelError(ValueError):
    pass


def key(name: str) -> str:
    return channel_name(name).casefold()


def resolve(conn: sqlite3.Connection, name: str, youtube_id: Optional[str] = None) -> Tuple[str, str]:
    """(channel id, display name) for a channel name, creating the channel the first time it is seen."""
    alias = key(name)
    row = None
    if youtube_id:
        row = conn.execute("SELECT * FROM channels WHERE youtube_id = ?", [youtube_id]).fetchone()
    if row is None:
        row = conn.execute("SELECT c.* FROM channel_aliases a JOIN channels c USING(channel_id) WHERE a.alias = ?",
                           [alias]).fetchone()
    if row is None:
        cid = channel_id(name)
        conn.execute("INSERT OR IGNORE INTO channels (channel_id, name) VALUES (?, ?)", [cid, channel_name(name)])
        row = conn.execute("SELECT * FROM channels WHERE channel_id = ?", [cid]).fetchone()
    conn.execute("INSERT OR IGNORE INTO channel_aliases (alias, channel_id) VALUES (?, ?)", [alias, row["channel_id"]])
    if youtube_id and not row["youtube_id"]:
        conn.execute("UPDATE channels SET youtube_id = ? WHERE channel_id = ? AND NOT EXISTS "
                     "(SELECT 1 FROM channels WHERE youtube_id = ?)", [youtube_id, row["channel_id"], youtube_id])
    return row["channel_id"], row["name"]


def assign(conn: sqlite3.Connection, item: dict) -> dict:
    """Point a video at its channel before it is stored."""
    if item.get("type") == "Video" and channel_name(item.get("series_name")):
        item["series_id"], item["series_name"] = resolve(conn, item["series_name"], item.get("channel_youtube_id"))
    return item


def regroup(conn: sqlite3.Connection) -> int:
    """Make every stored video agree with the channel table; returns how many changed. Cheap, safe to repeat."""
    changed = 0
    for r in conn.execute("SELECT item_id, series_id, series_name FROM items WHERE type = 'Video'").fetchall():
        if not channel_name(r["series_name"]):
            continue
        cid, name = resolve(conn, r["series_name"])
        if (r["series_id"], r["series_name"]) != (cid, name):
            conn.execute("UPDATE items SET series_id = ?, series_name = ? WHERE item_id = ?", [cid, name, r["item_id"]])
            changed += 1
    return changed


def _sync_items(conn: sqlite3.Connection, cid: str) -> None:
    name = conn.execute("SELECT name FROM channels WHERE channel_id = ?", [cid]).fetchone()["name"]
    conn.execute("UPDATE items SET series_name = ? WHERE type = 'Video' AND series_id = ?", [name, cid])


def _get(conn: sqlite3.Connection, cid: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM channels WHERE channel_id = ?", [cid]).fetchone()
    if row is None:
        raise ChannelError("Kanalen findes ikke")
    return row


def rename(conn: sqlite3.Connection, cid: str, new_name: str) -> None:
    name = channel_name(new_name)
    if not name:
        raise ChannelError("Navnet må ikke være tomt")
    _get(conn, cid)
    owner = conn.execute("SELECT channel_id FROM channel_aliases WHERE alias = ?", [key(name)]).fetchone()
    if owner and owner["channel_id"] != cid:
        raise ChannelError(f'Der findes allerede en kanal, der hedder "{name}". Slå dem sammen i stedet.')
    conn.execute("UPDATE channels SET name = ?, renamed = 1 WHERE channel_id = ?", [name, cid])
    conn.execute("INSERT OR IGNORE INTO channel_aliases (alias, channel_id) VALUES (?, ?)", [key(name), cid])
    _sync_items(conn, cid)


def merge(conn: sqlite3.Connection, source: str, target: str) -> None:
    """Fold one channel into another: its names, videos and YouTube id now belong to the target."""
    if source == target:
        raise ChannelError("En kanal kan ikke slås sammen med sig selv")
    src, dst = _get(conn, source), _get(conn, target)
    conn.execute("UPDATE channel_aliases SET channel_id = ? WHERE channel_id = ?", [target, source])
    conn.execute("UPDATE items SET series_id = ? WHERE type = 'Video' AND series_id = ?", [target, source])
    conn.execute("DELETE FROM channels WHERE channel_id = ?", [source])
    conn.execute("DELETE FROM channel_not_same WHERE a = ? OR b = ?", [source, source])
    if src["youtube_id"] and not dst["youtube_id"]:
        conn.execute("UPDATE channels SET youtube_id = ? WHERE channel_id = ?", [src["youtube_id"], target])
    _sync_items(conn, target)


def listing(conn: sqlite3.Connection) -> list:
    rows = conn.execute(
        """SELECT c.channel_id AS id, c.name, c.youtube_id, c.renamed,
                  (SELECT COUNT(*) FROM items i WHERE i.type = 'Video' AND i.series_id = c.channel_id) AS videos,
                  (SELECT json_group_array(alias) FROM channel_aliases a WHERE a.channel_id = c.channel_id) AS aliases
           FROM channels c ORDER BY c.name COLLATE NOCASE""").fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["aliases"] = [a for a in json.loads(d["aliases"]) if a != key(d["name"])]
        out.append(d)
    return out


def _compact(name: str) -> str:
    return "".join(ch for ch in key(name) if ch.isalnum())


def similar(a: str, b: str) -> Optional[str]:
    """Why two channel names look like the same channel, or None.

    One name inside the other ("colinfurze" / "2 Much ColinFurze") or nearly the same letters ("CMsports" /
    "CM4sports"). Short names are left out, they match too much by chance.
    """
    ca, cb = _compact(a), _compact(b)
    if min(len(ca), len(cb)) < 5 or ca == cb:
        return None
    if ca in cb or cb in ca:
        return "det ene navn står i det andet"
    if difflib.SequenceMatcher(None, ca, cb).ratio() >= 0.85:
        return "næsten samme navn"
    return None


def not_same(conn: sqlite3.Connection, one: str, other: str) -> None:
    """Remember that two channels are different, so they are never suggested as a pair again."""
    if one == other:
        raise ChannelError("En kanal kan ikke være forskellig fra sig selv")
    _get(conn, one), _get(conn, other)
    conn.execute("INSERT OR IGNORE INTO channel_not_same (a, b) VALUES (?, ?)", sorted([one, other]))


def suggestions(conn: sqlite3.Connection, rows: list, limit: int = 20) -> list:
    """Pairs of channels that are probably the same, the bigger one first so it is the natural merge target.

    rows: dicts with id, name, videos and youtube_id. Two channels with different YouTube ids are never paired,
    and nor are pairs someone marked as different (not_same).
    """
    out = []
    dismissed = {(r["a"], r["b"]) for r in conn.execute("SELECT a, b FROM channel_not_same")}
    rows = sorted(rows, key=lambda r: -r["videos"])[:500]
    for i, a in enumerate(rows):
        for b in rows[i + 1:]:
            if a.get("youtube_id") and b.get("youtube_id") and a["youtube_id"] != b["youtube_id"]:
                continue
            if tuple(sorted([a["id"], b["id"]])) in dismissed:
                continue
            why = similar(a["name"], b["name"])
            if why:
                out.append({"keep": {"id": a["id"], "name": a["name"], "videos": a["videos"]},
                            "merge": {"id": b["id"], "name": b["name"], "videos": b["videos"]}, "reason": why})
    return out[:limit]

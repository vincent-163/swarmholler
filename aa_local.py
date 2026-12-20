"""Local Anna's Archive metadata, tar byte-offset, and live mirror connector.

Provides three integrations for Swarmholler + rust-qbit:
1. Sub-file byte-offset resolution from `pilimi-zlib2-derived/*.tar.index.sqlite`
   and `torrents_byteoffsets` so rust-qbit downloads ONLY the exact pieces
   overlapping a book inside a multi-GB `.tar` torrent.
2. Offline SQLite FTS5 import (`aa_meta.db`) from Anna's Archive
   `annas_archive_meta__aacid__*.jsonl.seekable.zst` dumps.
3. Optional live search against a locally deployed Anna's Archive instance
   (`SWARMHOLLER_AA_URL` or `aa_url` in `swarmholler.local.json`).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import subprocess
import urllib.parse
import urllib.request
from contextlib import closing
from pathlib import Path
from typing import Any

from catalog_query import match_expression
import qbit_backend

ROOT = Path(__file__).resolve().parent
DB = ROOT / "aa_meta.db"
BYTEOFFSETS_DB = ROOT / "byteoffsets.db"


def _cfg() -> dict[str, Any]:
    return qbit_backend._load_local_config()


def pilimi_derived_dir() -> Path | None:
    raw = (
        os.environ.get("SWARMHOLLER_PILIMI_DERIVED_DIR")
        or _cfg().get("pilimi_derived_dir")
        or ""
    ).strip()
    if not raw:
        return None
    p = Path(raw)
    return p if p.is_dir() else None


def live_aa_url() -> str:
    return (
        os.environ.get("SWARMHOLLER_AA_URL") or _cfg().get("aa_url") or ""
    ).strip().rstrip("/")


def lookup_pilimi_tar_offset(torrent_name: str, source_id: str | int) -> tuple[int, int] | None:
    """Resolve `(byte_offset, byte_length)` inside a pilimi-zlib2 `.tar` torrent."""
    base = pilimi_derived_dir()
    if base is None:
        return None
    stem = Path(torrent_name).name.removesuffix(".torrent")
    candidates = [
        base / f"{stem}.tar.index.sqlite",
        base / f"{stem}.index.sqlite",
    ]
    idx_db = next((c for c in candidates if c.is_file()), None)
    if idx_db is None:
        return None
    sid = str(source_id).strip()
    try:
        with closing(
            sqlite3.connect(idx_db.as_uri() + "?mode=ro&immutable=1", uri=True)
        ) as db:
            row = db.execute(
                "SELECT offset, size FROM files WHERE name = ? AND size > 0 LIMIT 1",
                (sid,),
            ).fetchone()
            if row:
                return int(row[0]), int(row[1])
    except sqlite3.Error:
        return None
    return None


def lookup_byteoffset_md5(md5: str) -> list[dict[str, Any]]:
    """Look up `(btih/torrent_name, byte_offset, byte_length)` by MD5 from `byteoffsets.db`."""
    if not BYTEOFFSETS_DB.is_file() or not re.fullmatch(r"[0-9a-fA-F]{32}", md5):
        return []
    with closing(sqlite3.connect(BYTEOFFSETS_DB.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        return [
            dict(r)
            for r in db.execute(
                """
                SELECT btih, torrent_name AS name, byte_offset, byte_length,
                       lower(hex(md5)) AS md5, extension AS format
                FROM offsets WHERE md5 = ?
                """,
                (bytes.fromhex(md5),),
            )
        ]


def _extract_meta_record(obj: dict[str, Any], default_source: str) -> dict[str, Any] | None:
    meta = obj.get("metadata") if isinstance(obj.get("metadata"), dict) else obj
    if not isinstance(meta, dict):
        return None
    md5 = str(meta.get("md5") or obj.get("md5") or "").strip().lower()
    if md5 and not re.fullmatch(r"[0-9a-f]{32}", md5):
        md5 = ""

    title = (
        meta.get("Title")
        or meta.get("title")
        or meta.get("name")
        or ""
    )
    if isinstance(title, list):
        title = " ".join(str(x) for x in title if x)
    title = str(title).strip()

    author = meta.get("Authors") or meta.get("Author") or meta.get("author") or meta.get("authors") or ""
    if isinstance(author, list):
        author = ", ".join(str(x) for x in author if x)
    author = str(author).strip()

    if not title and not md5:
        return None

    year = str(meta.get("Year") or meta.get("year") or meta.get("Date") or "")[:4]
    lang = meta.get("Language") or meta.get("language") or meta.get("lang") or ""
    if isinstance(lang, list):
        lang = ",".join(str(x) for x in lang if x)
    fmt = str(meta.get("Extension") or meta.get("extension") or meta.get("format") or "").strip().lower()
    filesize = meta.get("filesize") or meta.get("Filesize") or meta.get("size") or 0
    try:
        filesize = int(filesize)
    except (TypeError, ValueError):
        filesize = 0

    aacid = str(obj.get("aacid") or "").strip()
    data_folder = str(obj.get("data_folder") or "").strip()
    return {
        "source_id": aacid or (f"aa_meta:{default_source}:{md5}" if md5 else ""),
        "md5": bytes.fromhex(md5) if md5 else None,
        "title": title,
        "author": author,
        "year": year,
        "lang": str(lang)[:32],
        "format": fmt[:16],
        "filesize": filesize,
        "data_folder": data_folder,
        "source": default_source,
    }


def _init_meta_db(db: sqlite3.Connection) -> None:
    db.executescript(
        """
        PRAGMA journal_mode=WAL;
        PRAGMA synchronous=NORMAL;
        PRAGMA cache_size=-131072;
        CREATE TABLE IF NOT EXISTS imported_files(name TEXT PRIMARY KEY, records INTEGER);
        CREATE TABLE IF NOT EXISTS books(
            id INTEGER PRIMARY KEY,
            source_id TEXT UNIQUE,
            md5 BLOB,
            title TEXT,
            author TEXT,
            year TEXT,
            lang TEXT,
            format TEXT,
            filesize INTEGER,
            data_folder TEXT,
            source TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_books_md5 ON books(md5) WHERE md5 IS NOT NULL;
        CREATE VIRTUAL TABLE IF NOT EXISTS terms USING fts5(
            title, author, content='books', content_rowid='id',
            tokenize='unicode61 remove_diacritics 2', detail=column, columnsize=0
        );
        """
    )


def import_zst_file(path: Path, limit: int = 0) -> int:
    """Stream-import an `annas_archive_meta__*.jsonl.seekable.zst` file into `aa_meta.db`."""
    path = Path(path)
    default_source = path.name.split("__")[2] if "__" in path.name else path.stem
    with closing(sqlite3.connect(DB, timeout=60)) as db:
        _init_meta_db(db)
        if db.execute("SELECT 1 FROM imported_files WHERE name=?", (path.name,)).fetchone():
            return 0
        proc = subprocess.Popen(
            ["zstd", "-dc", str(path)],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        inserted = 0
        batch: list[tuple[Any, ...]] = []
        try:
            assert proc.stdout is not None
            for raw_line in proc.stdout:
                raw_line = raw_line.strip()
                if not raw_line:
                    continue
                try:
                    obj = json.loads(raw_line)
                except ValueError:
                    continue
                rec = _extract_meta_record(obj, default_source)
                if not rec or not rec["source_id"]:
                    continue
                batch.append(
                    (
                        rec["source_id"],
                        rec["md5"],
                        rec["title"],
                        rec["author"],
                        rec["year"],
                        rec["lang"],
                        rec["format"],
                        rec["filesize"],
                        rec["data_folder"],
                        rec["source"],
                    )
                )
                if len(batch) >= 20000:
                    inserted += _flush_meta_batch(db, batch)
                    batch.clear()
                    if limit and inserted >= limit:
                        break
            if batch:
                inserted += _flush_meta_batch(db, batch)
                batch.clear()
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=5)
        with db:
            db.execute(
                "INSERT OR REPLACE INTO imported_files VALUES(?,?)",
                (path.name, inserted),
            )
            db.execute("INSERT INTO terms(terms) VALUES('rebuild')")
        return inserted


def _flush_meta_batch(db: sqlite3.Connection, batch: list[tuple[Any, ...]]) -> int:
    with db:
        before = db.total_changes
        db.executemany(
            """
            INSERT OR IGNORE INTO books(
                source_id, md5, title, author, year, lang, format, filesize, data_folder, source
            ) VALUES (?,?,?,?,?,?,?,?,?,?)
            """,
            batch,
        )
        return db.total_changes - before


def import_byteoffsets_zst(path: Path, inventory_path: Path) -> int:
    """Import Anna's Archive `torrents_byteoffsets_records` JSONL zst into `byteoffsets.db`."""
    import archive_map

    inv = archive_map.inventory(inventory_path)
    with closing(sqlite3.connect(BYTEOFFSETS_DB, timeout=60)) as db:
        db.executescript(
            """
            PRAGMA journal_mode=WAL;
            PRAGMA synchronous=NORMAL;
            CREATE TABLE IF NOT EXISTS offsets(
                md5 BLOB,
                btih TEXT,
                torrent_name TEXT,
                byte_offset INTEGER,
                byte_length INTEGER,
                extension TEXT,
                PRIMARY KEY(md5, btih, byte_offset)
            ) WITHOUT ROWID;
            """
        )
        proc = subprocess.Popen(
            ["zstd", "-dc", str(path)],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        inserted = 0
        batch: list[tuple[Any, ...]] = []
        try:
            assert proc.stdout is not None
            for raw_line in proc.stdout:
                raw_line = raw_line.strip()
                if not raw_line:
                    continue
                try:
                    obj = json.loads(raw_line)
                except ValueError:
                    continue
                meta = obj.get("metadata") if isinstance(obj.get("metadata"), dict) else obj
                md5 = str(meta.get("md5") or "").strip().lower()
                if not re.fullmatch(r"[0-9a-f]{32}", md5):
                    continue
                tname = str(
                    meta.get("torrent_filename")
                    or meta.get("torrent_name")
                    or meta.get("torrent")
                    or meta.get("filename")
                    or ""
                ).strip()
                ref = inv.get(tname) or inv.get(tname + ".torrent")
                if not ref:
                    continue
                off = (
                    meta.get("byte_start")
                    if meta.get("byte_start") is not None
                    else meta.get("offset")
                    if meta.get("offset") is not None
                    else meta.get("byte_offset")
                    if meta.get("byte_offset") is not None
                    else meta.get("start")
                )
                length = (
                    meta.get("byte_length")
                    if meta.get("byte_length") is not None
                    else meta.get("length")
                    if meta.get("length") is not None
                    else meta.get("size")
                )
                if off is None:
                    continue
                try:
                    off_i = int(off)
                    len_i = int(length) if length is not None else 0
                except (TypeError, ValueError):
                    continue
                if off_i < 0 or len_i < 0:
                    continue
                ext = str(meta.get("extension") or "").strip().lower()[:12]
                batch.append((bytes.fromhex(md5), ref[0], ref[1], off_i, len_i, ext))
                if len(batch) >= 50000:
                    with db:
                        before = db.total_changes
                        db.executemany(
                            "INSERT OR IGNORE INTO offsets VALUES(?,?,?,?,?,?)",
                            batch,
                        )
                        inserted += db.total_changes - before
                    batch.clear()
            if batch:
                with db:
                    before = db.total_changes
                    db.executemany(
                        "INSERT OR IGNORE INTO offsets VALUES(?,?,?,?,?,?)",
                        batch,
                    )
                    inserted += db.total_changes - before
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=5)
        return inserted


def search_live_aa(q: str = "", title: str = "", author: str = "", offset: int = 0, limit: int = 40) -> list[dict[str, Any]]:
    """Query a locally deployed Anna's Archive HTTP/Elasticsearch endpoint if configured."""
    base = live_aa_url()
    if not base:
        return []
    q_s = q.strip()
    t_s = title.strip()
    a_s = author.strip()
    if not (q_s or t_s or a_s):
        return []
    # Support direct Elasticsearch index query (e.g. http://127.0.0.1:9200/aarecords__*)
    if ":9200" in base or "/aarecords" in base:
        url = base if base.endswith("/_search") else f"{base}/_search"
        must: list[dict[str, Any]] = []
        if q_s:
            if m := re.fullmatch(r"(?:md5:)?([0-9a-f]{32})", q_s, re.I):
                must.append({"ids": {"values": [f"md5:{m[1].lower()}"]}})
            else:
                must.append(
                    {
                        "multi_match": {
                            "query": q_s,
                            "fields": [
                                "search_only_fields.search_title^4",
                                "search_only_fields.search_author^3",
                                "search_only_fields.search_text^2",
                                "search_only_fields.search_isbn13^3",
                                "search_only_fields.search_doi^3",
                                "search_only_fields.search_original_filename",
                                "search_only_fields.search_publisher",
                                "search_only_fields.search_description_comments",
                            ],
                        }
                    }
                )
        if t_s:
            must.append({"match": {"search_only_fields.search_title": t_s}})
        if a_s:
            must.append({"match": {"search_only_fields.search_author": a_s}})
        es_query: dict[str, Any] = must[0] if len(must) == 1 else {"bool": {"must": must}}
        payload = json.dumps(
            {
                "from": offset,
                "size": limit,
                "query": es_query,
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            url, data=payload, method="POST", headers={"Content-Type": "application/json"}
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=8) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except Exception:
            return []
        hits = []
        for item in data.get("hits", {}).get("hits", []):
            src = item.get("_source") or {}
            ud = src.get("file_unified_data") or {}
            sf = src.get("search_only_fields") or {}
            rid = str(src.get("id") or item.get("_id") or "")
            md5 = rid[4:] if rid.startswith("md5:") and len(rid) == 36 else ""
            langs = ud.get("most_likely_language_codes") or sf.get("search_most_likely_language_code") or []
            hits.append(
                {
                    "source_id": rid or f"es:{md5}",
                    "md5": md5,
                    "title": ud.get("title_best") or sf.get("search_title") or "",
                    "author": ud.get("author_best") or sf.get("search_author") or "",
                    "year": str(ud.get("year_best") or sf.get("search_year") or ""),
                    "lang": ",".join(langs) if isinstance(langs, list) else str(langs),
                    "format": ud.get("extension_best") or sf.get("search_extension") or "",
                    "content_type": ud.get("content_type_best") or sf.get("search_content_type") or "",
                    "filesize": ud.get("filesize_best") or sf.get("search_filesize") or 0,
                }
            )
        return hits
    return []


def search(q: str = "", title: str = "", author: str = "", offset: int = 0, limit: int = 40) -> list[dict[str, Any]]:
    """Search local `aa_meta.db` (and live local AA Elasticsearch if configured)."""
    results: list[dict[str, Any]] = []
    if live_aa_url():
        results.extend(search_live_aa(q, title, author, offset, limit))
        if len(results) >= limit:
            return results[:limit]

    if not DB.is_file():
        return results

    text = q.strip()
    clauses: list[str] = []
    params: list[Any] = []
    if m := re.fullmatch(r"(?:md5:)?([0-9a-f]{32})", text, re.I):
        clauses.append("md5 = ?")
        params.append(bytes.fromhex(m[1]))
        text = ""
    expr = match_expression(text, title, author)
    if expr:
        clauses.append("id IN (SELECT rowid FROM terms WHERE terms MATCH ? LIMIT ? OFFSET ?)")
        if len(clauses) == 1:
            params.extend([expr, limit, offset])
            offset = 0
        else:
            params.extend([expr, -1, 0])
    if not clauses:
        return results

    with closing(sqlite3.connect(DB.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute(
            """
            SELECT source_id, lower(hex(md5)) AS md5, title, author, year, lang,
                   format, filesize, data_folder, source
            FROM books WHERE """
            + " AND ".join(clauses)
            + " LIMIT ? OFFSET ?",
            [*params, max(0, limit - len(results)), offset],
        )
        for r in rows:
            d = dict(r)
            d["md5"] = d["md5"] or ""
            results.append(d)
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    p_zst = sub.add_parser("import-zst")
    p_zst.add_argument("files", nargs="+", type=Path)
    p_zst.add_argument("--limit", type=int, default=0)
    p_bo = sub.add_parser("import-byteoffsets")
    p_bo.add_argument("zst", type=Path)
    p_bo.add_argument("inventory", type=Path)
    args = parser.parse_args()
    if args.action == "import-zst":
        for f in args.files:
            print(f.name, import_zst_file(f, limit=args.limit), "records", flush=True)
    elif args.action == "import-byteoffsets":
        print(
            args.zst.name,
            import_byteoffsets_zst(args.zst, args.inventory),
            "byte-offset records",
            flush=True,
        )

"""One search across installed catalogs, with an explicit remote option."""

import importlib
import re
from concurrent.futures import ThreadPoolExecutor
from itertools import zip_longest
from pathlib import Path

import aa_dois

ROOT = Path(__file__).resolve().parent
LOCAL = {
    "native": "native_aa",
    "aa_meta": "aa_local",
    "books": "swarmholler",
    "libgen": "libgen",
    "zlib3": "zlib3",
    "iacr": "papers",
    "arxiv": "arxiv_index",
}
DATABASES = {
    k: ROOT / (("arxiv" if k == "arxiv" else "aa_meta" if k == "aa_meta" else v) + ".db")
    for k, v in LOCAL.items()
}


def installed():
    import aa_local

    keys = [key for key, path in DATABASES.items() if path.is_file()]
    if "aa_meta" not in keys and aa_local.live_aa_url():
        keys.insert(0, "aa_meta")
    return keys


def merge(groups):
    seen = set()
    for batch in zip_longest(*groups):
        for hit in batch:
            if not hit:
                continue
            key = hit.get("md5") or hit.get("record_id") or hit["source_id"]
            if key not in seen:
                seen.add(key)
                yield hit


def local(book_search, catalog, q="", title="", author="", offset=0, limit=40):
    def run(key):
        query = (
            book_search
            if key == "books"
            else importlib.import_module(LOCAL[key]).search
        )
        return query(
            q,
            title,
            author,
            0 if catalog == "all" else offset,
            limit + offset if catalog == "all" else limit,
        )

    if q.lower().startswith("md5:"):
        q=q[4:]
    if catalog == "all" and not (title or author):
        import scimag
        from scry_lookup import parse_doi

        if doi := parse_doi(q):
            rows = run("native") if DATABASES["native"].is_file() else []
            for r in scimag.lookup(doi):
                if any(h.get("md5") == r["md5"] for h in rows):
                    continue
                rows.append(
                    dict(
                        source_id="scimag:" + str(r["scimag_id"]),
                        doi=doi,
                        url="https://doi.org/" + doi,
                        md5=r["md5"],
                        title=doi,
                        format="pdf",
                    )
                )
            if not rows and aa_dois.contains(doi):
                rows.append(
                    dict(
                        source_id="scihub:" + doi,
                        title=doi,
                        doi=doi,
                        url="https://doi.org/" + doi,
                    )
                )
            return rows[offset : offset + limit]
    if catalog == "all":
        available = installed()
        if not available:
            raise ValueError("No catalogs installed")
        with ThreadPoolExecutor(max_workers=4) as pool:
            rows = list(merge(pool.map(run, available)))
        return rows[offset : offset + limit]
    if catalog not in installed():
        raise ValueError("Build the selected index first")
    return run(catalog)


def remote(q, title, author, limit, family="all", content_type=None):
    from scry_lookup import lookup, parse_doi

    if family != "all":
        return lookup(q, title, author, limit, family, content_type)
    families = ["journals"] if parse_doi(q) else ["files", "journals", "metadata"]
    if re.fullmatch(r"(?:md5:)?[a-f0-9]{32}", q, re.I):
        families = ["files", "journals"]

    def run(f):
        return lookup(q, title, author, limit, f, content_type)

    with ThreadPoolExecutor(max_workers=3) as pool:
        return list(merge(pool.map(run, families)))[:limit]


def sources(book_search, digest):
    """Return exact hash matches only. Keep reported hashes separate."""
    import archive_map

    hits = []
    if DATABASES["books"].is_file() and (ROOT / "releases.db").is_file():
        hits.extend(r for r in book_search(digest, limit=-1) if r.get("btih"))
    if DATABASES["zlib3"].is_file():
        import zlib3

        hits.extend(
            r for r in zlib3.search(digest) if r.get("btih") and r.get("md5") == digest
        )
    from releases import libgen_release, native_releases

    if DATABASES["native"].is_file():
        import native_aa

        for row in native_aa.search(digest):
            hits.extend(native_releases(row))
    if DATABASES["libgen"].is_file():
        import libgen

        for row in libgen.search(digest):
            mapped = libgen_release(row)
            if mapped:
                hits.append(mapped)
    for r in archive_map.lookup(digest):
        r.update(
            source_id="file:" + r["btih"] + ":" + str(r["index"]), format=r["extension"]
        )
        hits.append(r)
    import aa_local

    for r in aa_local.lookup_byteoffset_md5(digest):
        r.update(
            source_id=f"offset:{r['btih']}:{r['byte_offset']}:{r['byte_length']}",
        )
        hits.append(r)
    return hits


def enrich(rows, book_search):
    import scimag

    for row in rows:
        if row.get("doi"):
            row["aa_scihub"] = aa_dois.contains(row["doi"])
            refs = scimag.lookup(row["doi"])
            if refs:
                row["scimag"] = refs
                if len(refs) == 1:
                    row["scimag_match"] = bool(
                        row.get("md5") and row.get("md5") == refs[0]["md5"]
                    )
        if row.get("md5") and not row.get("btih"):
            candidates = sources(book_search, row["md5"])
            if candidates:
                choice = next(
                    (c for c in candidates if c["source_id"] == row["source_id"]),
                    candidates[0],
                )
                row.update(
                    name=choice["name"],
                    btih=choice["btih"],
                    download_id=choice["source_id"],
                )
    return rows

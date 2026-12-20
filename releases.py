"""Resolve deterministic source IDs and native paths against a pinned inventory."""

import re
from functools import lru_cache
from pathlib import Path

import archive_map

ROOT = Path(__file__).resolve().parent
INVENTORY = ROOT / "aa-index/torrents.json"


@lru_cache(maxsize=1)
def _inventory(path, mtime):
    return archive_map.inventory(path)


def inventory():
    return (
        _inventory(INVENTORY, INVENTORY.stat().st_mtime_ns)
        if INVENTORY.is_file()
        else {}
    )


def ref(name):
    entry = inventory().get(name)
    if entry is None:
        return None
    btih, name, group, url = entry
    return dict(btih=btih, name=name, url=url, group_name=group)


def libgen_release(hit):
    match = re.fullmatch(r"libgenrs:(fiction|nonfiction):(\d+)", str(hit["source_id"]))
    if not match:
        return None
    start = int(match[2]) // 1000 * 1000
    name = f"f_{start}.torrent" if match[1] == "fiction" else f"r_{start:03d}.torrent"
    group = "libgen_rs_fic" if match[1] == "fiction" else "libgen_rs_non_fic"
    release = ref((group, name))
    if not release:
        return None
    return dict(hit, **release, match_hash=True)


def native_releases(hit):
    for i, record in enumerate(hit.get("torrent_paths", [])):
        path = record.get("torrent_path")
        name = Path(path).name if isinstance(path, str) else ""
        release = ref(path) or ref(name)
        if not release or record.get("file_level2"):
            continue
        filename = record.get("file_level1")
        source_id = f"native:{hit['md5']}:{i}"
        if isinstance(filename, str) and filename:
            yield dict(hit, **release, source_id=source_id, native_file=filename)
        elif release["group_name"].startswith(("libgen_li_", "libgen_rs_")):
            # AA often names only a release. Resolve nothing until a unique
            # filename in the verified manifest matches the record MD5.
            yield dict(hit, **release, source_id=source_id, match_hash=True)


def cached_manifest(hit, peers=False):
    from gather_manifests import CACHE, fetch
    from manifests import retrieve
    import qbit_backend

    name = hit["name"]
    path = INVENTORY.parent / Path(name).name
    if path.is_file():
        return path
    target = CACHE / (hit["btih"] + ".torrent")
    if target.is_file():
        return target
    cfg = qbit_backend.QBitConfig.from_env()
    if cfg and cfg.bt_backup_dir:
        local_tor = Path(cfg.bt_backup_dir) / (hit["btih"] + ".torrent")
        if local_tor.is_file():
            return local_tor
    if cfg and qbit_backend.backend_mode() == "qbit":
        try:
            client = qbit_backend.get_client()
            info = client.get_torrent(hit["btih"])
            if info and info.get("has_metadata"):
                CACHE.mkdir(exist_ok=True)
                return client.fetch_manifest(hit["btih"], target, timeout=20)
        except Exception:
            pass
    release = ref(hit["btih"] + ".torrent")
    if not peers and release and release["btih"] == hit["btih"]:
        CACHE.mkdir(exist_ok=True)
        fetch(release, target, "20261210000000")
        return target
    return retrieve(hit["btih"], CACHE, name, peers)

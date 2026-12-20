"""Opt-in metadata-only BitTorrent client. No book payloads."""

import re
import subprocess
import tempfile
from pathlib import Path

from bencode_torrent import parse_torrent_file
import qbit_backend


def verify(path, btih):
    manifest = parse_torrent_file(path, expected_btih=btih)
    return manifest.to_aria2_listing()


def retrieve(btih, folder, name, peers=False):
    if not re.fullmatch("[a-f0-9]{40}", btih):
        raise ValueError("Invalid infohash")
    folder.mkdir(exist_ok=True)
    result = folder / (btih + ".torrent")
    if result.exists():
        return result
    # Prefer local rust-qbit / BT_backup when configured (works offline & avoids Wayback limits)
    if qbit_backend.backend_mode() == "qbit" and qbit_backend.QBitConfig.from_env() is not None:
        client = qbit_backend.get_client()
        with tempfile.TemporaryDirectory(dir=folder) as temp:
            tmp = Path(temp) / (btih + ".torrent")
            try:
                client.fetch_manifest(btih, tmp, timeout=90 if peers else 20)
                verify(tmp, btih)
                tmp.replace(result)
                return result
            except Exception:
                if peers:
                    raise
                # Fall through to Wayback archive if torrent wasn't already cached locally
    with tempfile.TemporaryDirectory(dir=folder) as temp:
        if not peers:
            if re.fullmatch(r"pilimi-zlib2?-[0-9]+-[0-9]+[.]torrent", name):
                group = "zlib"
            elif re.fullmatch(
                r"annas_archive_data__aacid__[a-z0-9_T-]+[.]torrent", name
            ):
                group = "annas_archive_data__aacid"
            else:
                raise ValueError("Unknown archive filename")
            url = (
                "https://web.archive.org/web/20261210000000id_/https://annas-archive.gl/dyn/small_file/torrents/managed_by_aa/"
                + group
                + "/"
                + name
            )
            subprocess.run(
                [
                    "curl",
                    "-fsSL",
                    "--proto",
                    "=https",
                    "--max-time",
                    "90",
                    "--max-filesize",
                    "134217728",
                    "-o",
                    str(Path(temp) / name),
                    url,
                ],
                check=True,
            )
        else:
            subprocess.run(
                [
                    "aria2c",
                    "--no-conf",
                    "--bt-metadata-only=true",
                    "--bt-save-metadata=true",
                    "--enable-dht=true",
                    "--seed-time=0",
                    "--summary-interval=0",
                    "--console-log-level=warn",
                    "--dir=" + temp,
                    "magnet:?xt=urn:btih:" + btih,
                ],
                check=True,
                timeout=90,
            )
        matches = list(Path(temp).glob("*.torrent"))
        if len(matches) != 1:
            raise ValueError("No unique manifest received")
        verify(matches[0], btih)
        matches[0].replace(result)
    return result

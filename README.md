# Swarmholler

Swarmholler is a local search engine for books and papers. It builds SQLite indexes from Anna’s Archive database dumps and other catalogs. You can search them offline from a browser or terminal.

When you pick a file, Swarmholler can look up which torrent contains it, fetch the pieces it needs, and check the result against the catalog hash. For papers with a DOI, it can also look for an open-access PDF via OpenAlex.

## Try it

On macOS or Linux you’ll need Python 3.11+ with SQLite FTS5 and curl. You can fetch an open-access paper before building any indexes.

```sh
git clone https://github.com/emberian/swarmholler.git
cd swarmholler
./swarmholler --doi 10.21105/joss.00024
```

That asks OpenAlex where to find the [corner.py paper](https://doi.org/10.21105/joss.00024) and saves a PDF in `downloads/`.

To try offline search, build the starter catalog. Our first build put 11.86 million records in a 1.71 GiB SQLite file. Allow about 11 GiB free during the build, including 4.5 GB of metadata downloaded over HTTPS.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install duckdb==2.0.1
.venv/bin/python fetch.py
.venv/bin/python build.py
./swarmholler --author 'Le Guin' --title darkness
./swarmholler --open
```

At this point you can unplug the network and keep searching. The starter catalog combines a [Z-Library snapshot through August 2022](https://huggingface.co/datasets/P1ayer-1/annas-archive-index) with Project Gutenberg. DuckDB reads the Parquet files during import. SQLite FTS5 handles search.

## Why does a 200 kB paper need a 639 MB download?

Take [this BMJ paper about swallowed coins](https://doi.org/10.1136/bmj.b5066). The [SciMag index](GUIDE.md#other-indexes) maps its DOI to record 44,768,452 and an MD5. The PDF is 200,751 bytes. It lives in `libgen.scimag44768000-44768999.zip`, a 639,239,745-byte ZIP inside a torrent covering 100,000 paper IDs.

Swarmholler checks the torrent manifest against the archived infohash, requests the one ZIP, then checks the PDFs inside against the expected MD5. It keeps the matching PDF and discards the ZIP. That’s a lot of bandwidth for a paper that fits on a floppy.

Other collections have one file per book. Some use a hash as the filename. Others use a numeric ID. The two LibGen fiction collections share 945 torrent filenames. Each of those names refers to two different torrents. That’s why the [resolver](releases.py) cares which collection a record came from.

A catalog hit can outlive every seed. The hash tells you whether you got the expected bytes. It can’t make somebody come online.

## How much should I download?

| What you want | Where to start |
|---|---|
| Search Anna’s February 2026 snapshot without building an index | [Optional online search via Scry](GUIDE.md#search-the-hosted-snapshot). Requires a key and sends your query to Scry. |
| Add LibGen, Sci-Hub DOI lookups and book-to-torrent mappings | [Selected tables from Anna’s export](GUIDE.md#import-annas-archive-metadata), about 1.73 GiB compressed |
| Search the original book and journal indexes locally | [Import one shard at a time](GUIDE.md#expand-the-local-search-index). The 24 compressed shards take about 260 GB. Leave room for the SQLite indexes too. |
| Add arXiv, IACR ePrint or SciMag | [Other indexes](GUIDE.md#other-indexes) |
| Inspect a manifest or retrieve a file | [Download commands and privacy notes](GUIDE.md#save-a-file) |

Open **Local index coverage** in the browser or run `python3 inventory.py` to see what’s actually on your machine. The collections overlap. Adding up their row counts will give you an impressively wrong answer.

## rust-qbit Piece-Selective Backend & Local Anna's Archive Index (Fork Extensions)

This fork extends Swarmholler with:

- **Pure-Python `.torrent` parser (`bencode_torrent.py`)**: Verifies v1 SHA-1 infohashes, indexes file entries, and computes exact piece ranges without requiring `aria2c`.
- **Piece-selective `rust-qbit` backend (`qbit_backend.py`)**: Connects to [`rust-qbit`](https://github.com/vincent-163/rust-qbit) (using `/api/v2/torrents/piecePrio` and `/api/v2/torrents/pieceData`) so downloading a single book—or even a sub-file byte range inside a multi-GB `.tar` archive—fetches **only the overlapping pieces** and streams verified bytes directly. Reuses torrents already running in `rust-qbit` and checks local `BT_backup/` for instant manifest lookups.
- **Local Anna's Archive metadata & tar byte-offset connector (`aa_local.py`)**:
  - Import `annas_archive_meta__aacid__*.jsonl.seekable.zst` dumps into an offline SQLite FTS5 catalog (`aa_meta.db`):
    ```sh
    python3 aa_local.py import-zst /path/to/annas_archive_meta__*.jsonl.seekable.zst
    ```
  - Import `torrents_byteoffsets_records` into `byteoffsets.db`, or point `pilimi_derived_dir` at `pilimi-zlib2-derived/` (`*.tar.index.sqlite`) for sub-file byte-offset piece selection.
  - Optional live search against a locally deployed Anna's Archive Elasticsearch endpoint (`SWARMHOLLER_AA_URL`).
- **Swarmholler piece pinning & Anna's Archive preservation maintainer (`import_all_aa_torrents.py`, `aa_maintainer.py`)**:
  - `import_all_aa_torrents.py`: Batch-imports all non-obsolete Anna's Archive torrents from `aa-index/torrents.json` into `rust-qbit` with all pieces initially set to Don't Download (`0`).
  - `qbit_backend.py`: Persists every piece range requested/read through Swarmholler in `pinned_pieces.db` and elevates it to Highest priority (`7`).
  - `aa_maintainer.py`: Continuously maintains piece priorities based on live peer piece lists (`GET /api/v2/torrents/peerPieces`):
    - Swarmholler pinned pieces -> Highest (`7`, exempt from GC)
    - `0` peers -> Normal (`4`)
    - `1` peer -> Low (`1`)
    - `>= 2` peers -> Don't Download (`0`)
    - When disk usage exceeds `--gc-threshold-tib` (default 70 TiB), explicitly prunes via `POST /api/v2/torrents/prunePieces` ONLY `priority == 0` pieces with `>= 3` peers offering them, ordered by highest upload count first.
    - When disk usage exceeds `--pause-threshold-tib` (default 100 TiB), pauses downloads via `POST /api/v2/transfer/setDownloadsPaused` while keeping seeding and peer observation active.
- **LAN Web UI hosting**: Run `./swarmholler --serve --host 0.0.0.0 --port 8743` with direct browser download links (`/downloads/<md5>.<ext>`).

Configure via environment variables (`SWARMHOLLER_QBIT_URL`, `SWARMHOLLER_QBIT_USER`, `SWARMHOLLER_QBIT_PASS`, `SWARMHOLLER_BT_BACKUP_DIR`, `SWARMHOLLER_PILIMI_DERIVED_DIR`, `SWARMHOLLER_AA_URL`) or a git-ignored `swarmholler.local.json` file.

Swarmholler is an independent project unaffiliated with Anna’s Archive.

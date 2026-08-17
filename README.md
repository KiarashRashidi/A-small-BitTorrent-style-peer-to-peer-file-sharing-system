# BitTorrent Final Project

A small BitTorrent-style peer-to-peer file-sharing system implemented in Python using only the standard library. The project contains a threaded HTTP tracker, TCP peers, bencoded metainfo support, piece hashing/verification, event logging, reproducible demos, and inspection tools.

## Requirements

- Python 3.10 or newer (the code uses modern type-hint syntax such as `list[str]` and `X | Y`).
- No third-party Python packages are required to run the tracker, peer, demos, or metainfo tools.
- The examples use `127.0.0.1`; the same components can communicate across reachable hosts when the announce URL and peer addresses are configured accordingly.

## Repository layout

```text
common/
  bencode.py          Strict bencode encoder/decoder used by torrents and tracker responses
  logger.py           Thread-safe event logger with the required header/body format
  metainfo.py         Torrent creation, parsing, info-hash, file layout, and piece verification

tracker/
  tracker.py          Threaded HTTP tracker and peer registry
  logs/               Tracker log output

peer/
  peer.py             Peer node, torrent sessions, TCP wire protocol, upload/download logic
  torrents/           Sample single-file and multi-file .torrent files
  logs/               Peer and per-torrent session logs

demo/
  run_demo.py         Required end-to-end seeder/leecher demonstration
  run_bonus_demo.py   Deterministic demonstrations of optional features

tools/
  create_torrent.py   Build a bencoded .torrent file from one or more source files
  inspect_torrent.py  Print metainfo and optionally verify data pieces
  render_evidence.py  Render selected logs/results as screenshots
  create_architecture.py
                      Generate evidence/architecture.png

evidence/              JSON results, transcripts, screenshots, and demo runtime evidence
tmp/                   Local/generated report-rendering files
report.pdf             Project report
```

## Data flow

The system has three logical layers:

```text
source files
    │
    ├─ tools/create_torrent.py
    │      └─ common.metainfo.build_torrent()
    │          └─ bencoded .torrent: announce + info + piece SHA-1 hashes
    │
    ├─ TrackerClient ── HTTP GET /announce ──> Tracker
    │                                           │
    │                                           └─ bencoded peer list
    │
    └─ PeerNode / TorrentSession
           └─ TCP peer handshake (info_hash + peer_id)
                └─ bitfield / interested / unchoke
                     └─ request blocks -> piece blocks
                          └─ SHA-1 verification -> write data -> HAVE
```

The tracker is only a discovery service. It stores a peer record for each torrent `info_hash`, including the peer ID, IP address, port, transfer counters, and remaining bytes. It does not transfer file data.

### 1. Creating and reading metainfo

`common/metainfo.py` creates both single-file and multi-file torrents. It concatenates the source files in order, divides the stream into pieces, and stores one SHA-1 digest per piece in the bencoded `pieces` field. For a multi-file torrent, one piece is allowed to cross a file boundary.

`MetaInfo.load()` decodes the torrent, computes the SHA-1 `info_hash` of the bencoded `info` dictionary, validates the piece count, and builds a safe local file layout. Path components are checked so torrent paths cannot escape the selected data directory.

### 2. Tracker announce cycle

Each `TorrentSession` owns a `TrackerClient`. Its tracker thread sends:

- `started` when the session begins;
- regular announces containing `uploaded`, `downloaded`, and `left` counters;
- `completed` after every piece has been verified; and
- `stopped` during graceful shutdown.

The tracker handles requests through `ThreadingHTTPServer`. `/announce` updates the registry and returns a bencoded response containing the announce interval, seeder/leecher counts, and other peers for the same torrent. `/health` (and `/`) provides a simple health response, while `/status` returns the current registry as JSON. A cleanup thread removes peers that have stopped announcing.

### 3. Peer connection and transfer

`PeerNode` opens a TCP listening socket and creates one `TorrentSession` per supplied `.torrent` file. It accepts incoming sockets while each session independently announces to the tracker and connects to discovered peers.

`PeerConnection` validates the standard BitTorrent protocol handshake and checks that the remote `info_hash` matches the session. After the handshake, peers exchange a bitfield and use the implemented wire messages:

| Message | Purpose |
| --- | --- |
| `bitfield` | Advertises pieces currently available from a peer |
| `interested` / `not interested` | Indicates whether a peer needs data |
| `choke` / `unchoke` | Controls whether requests may be served |
| `have` | Announces a newly completed piece |
| `request` | Requests a block of a piece, up to 16 KiB |
| `piece` | Carries the requested block |

Downloads use a small four-request pipeline. The `PieceStore` tracks pending blocks, assembles them into complete pieces, compares the assembled bytes with the expected SHA-1 digest, and writes verified data through the metainfo file layout. Only verified pieces become available for upload. If a piece is rejected, the connection is closed and pending work is reissued to another peer when one is available.

When a piece completes, the session sends `have` to existing connections. A completed leecher therefore becomes an uploader and can relay the file to another peer.

### 4. Persistence and logging

For each torrent, `PieceStore` writes state under `<data-dir>/.torrent-state/<info_hash>.json`. The state records completed piece indexes and is reconciled with a fresh SHA-1 scan when the peer starts. This makes interrupted downloads resumable without trusting an invalid or stale state file.

`common/logger.py` writes a header with component, filename, creation time, and last modification time, followed by timestamped event rows. Tracker, peer, and per-torrent session logs make the announce, connection, request, verification, recovery, and shutdown sequence observable.

## Running the project

Run commands from the repository root in PowerShell.

### Reproducible required demo

The main demo starts one tracker, a seeder peer, and a leecher peer in the same Python process. It creates a single-file and a multi-file torrent, downloads both, verifies every piece, writes JSON/transcript evidence, and exits with status code `0` on success.

```powershell
python demo/run_demo.py
```

Generated/updated outputs include:

- `evidence/results.json`
- `evidence/demo_output.txt`
- `evidence/runtime/`
- `tracker/logs/`
- `peer/logs/`
- `peer/torrents/`

### Bonus demonstrations

```powershell
python demo/run_bonus_demo.py
```

This runs four deterministic checks:

1. A corrupted upload is rejected, then the piece is recovered from a good peer.
2. A completed relay peer uploads to a later consumer (`Seeder -> Relay -> Consumer`).
3. A partially downloaded file resumes from verified pieces after restart.
4. Missing-piece selection prefers the lowest observed peer availability (rarest-first).

Results are written to `evidence/bonus_results.json` and `evidence/bonus_output.txt`.

### Run the tracker and peers separately

Start the tracker first:

```powershell
python tracker/tracker.py --host 127.0.0.1 --port 6969 --interval 2 --log tracker/logs/tracker.log
```

The tracker port must match the `announce` URL stored in every torrent. The committed sample torrents may contain an announce port from an earlier generated run, so inspect them first or regenerate them with `tools/create_torrent.py` using `http://127.0.0.1:6969/announce`.

Start a seeder and a leecher in separate terminals. Replace the data directories if you want to preserve or isolate their files:

```powershell
python peer/peer.py `
  --torrent peer/torrents/sample-single.torrent peer/torrents/sample-multi.torrent `
  --data-dir evidence/runtime/seed-data `
  --peer-id -PYBTSEED-0000000001 `
  --log peer/logs/seed.log `
  --status-interval 2
```

```powershell
python peer/peer.py `
  --torrent peer/torrents/sample-single.torrent peer/torrents/sample-multi.torrent `
  --data-dir evidence/runtime/leecher-data `
  --peer-id -PYBTLEECH-000000001 `
  --log peer/logs/leecher.log `
  --status-interval 2
```

The sample torrents must contain an announce URL pointing to the tracker you started. For a custom tracker port or new source files, generate fresh metainfo as described below.

## Utility commands

Create a single-file torrent:

```powershell
python tools/create_torrent.py `
  --announce http://127.0.0.1:6969/announce `
  --output peer/torrents/example.torrent `
  --piece-length 16384 `
  --name example.bin `
  path/to/example.bin
```

Create a multi-file torrent by passing multiple source paths:

```powershell
python tools/create_torrent.py `
  --announce http://127.0.0.1:6969/announce `
  --output peer/torrents/example-multi.torrent `
  path/to/alpha.txt path/to/beta.txt
```

Inspect metainfo and its info hash:

```powershell
python tools/inspect_torrent.py peer/torrents/sample-single.torrent
```

Verify the pieces against downloaded data:

```powershell
python tools/inspect_torrent.py `
  peer/torrents/sample-single.torrent `
  --data-dir evidence/runtime/leecher-data
```

## Design notes

- `common.bencode` is implemented locally so the torrent and tracker protocol do not depend on an external bencoding package.
- The tracker and peer services are separated: the tracker discovers peers, while peers transfer and verify data directly over TCP.
- The operating system may split or combine application messages into different TCP packets. Correctness is checked at the BitTorrent message and SHA-1 piece levels, not by assuming a particular packet boundary.
- This is an educational localhost-oriented implementation. It does not attempt NAT traversal, encryption, DHT discovery, choking algorithms, or production security hardening.

## Validation

The reproducible demos are the primary integration checks. `tools/inspect_torrent.py` provides a focused metainfo and piece-verification check, and the event logs/transcripts under `evidence/` provide observable execution evidence.

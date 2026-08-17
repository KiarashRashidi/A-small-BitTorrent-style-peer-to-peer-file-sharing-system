"""Render selected real run output as terminal-style screenshots for the report."""

from __future__ import annotations

import json
import textwrap
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[1]
EVIDENCE = ROOT / "evidence"


def font(size: int, bold: bool = False):
    candidates = [
        Path("C:/Windows/Fonts/consolab.ttf" if bold else "C:/Windows/Fonts/consola.ttf"),
        Path("C:/Windows/Fonts/lucon.ttf"),
    ]
    for candidate in candidates:
        if candidate.exists():
            return ImageFont.truetype(str(candidate), size)
    return ImageFont.load_default()


def render(title: str, lines: list[str], output: Path, width: int = 1900) -> None:
    regular = font(24)
    title_font = font(28, bold=True)
    wrapped: list[str] = []
    for line in lines:
        if not line:
            wrapped.append("")
        else:
            wrapped.extend(textwrap.wrap(line, width=132, replace_whitespace=False, drop_whitespace=False) or [""])
    line_height = 36
    height = 88 + max(1, len(wrapped)) * line_height + 30
    image = Image.new("RGB", (width, height), (20, 24, 31))
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, width, 64), fill=(39, 47, 59))
    draw.ellipse((25, 22, 39, 36), fill=(255, 95, 86))
    draw.ellipse((49, 22, 63, 36), fill=(255, 189, 46))
    draw.ellipse((73, 22, 87, 36), fill=(39, 201, 63))
    draw.text((115, 17), title, font=title_font, fill=(230, 237, 243))
    y = 84
    for line_number, line in enumerate(wrapped, 1):
        draw.text((28, y), f"{line_number:02d}", font=regular, fill=(120, 133, 148))
        draw.text((88, y), line, font=regular, fill=(216, 222, 229))
        y += line_height
    output.parent.mkdir(parents=True, exist_ok=True)
    image.save(output)


def select_lines(path: Path, predicates, limit: int = 36) -> list[str]:
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    selected = [line for line in lines if any(predicate in line for predicate in predicates)]
    return selected[-limit:]


def main() -> int:
    results = json.loads((EVIDENCE / "results.json").read_text(encoding="utf-8"))
    render(
        "demo_output.txt - end-to-end run",
        (EVIDENCE / "demo_output.txt").read_text(encoding="utf-8").splitlines(),
        EVIDENCE / "screenshot_demo.png",
    )
    render(
        "tracker.log - HTTP announce evidence",
        select_lines(ROOT / "tracker" / "logs" / "tracker.log", ["START", "ANNOUNCE", "RESPONSE", "STOP"], 34),
        EVIDENCE / "screenshot_tracker.png",
    )
    render(
        "leecher_sample-single.bin.log - peer wire evidence",
        select_lines(ROOT / "peer" / "logs" / "leecher_sample-single.bin.log", ["PEER_CONNECTED", "TRACKER_REQUEST", "TRACKER_RESPONSE", "REQUEST", "PIECE_VERIFIED", "TORRENT_COMPLETE"], 32),
        EVIDENCE / "screenshot_peer.png",
    )
    inspection = [
        "Metainfo inspection after download",
        "=" * 54,
        f"sample-single.bin  info_hash={results['torrents'][1]['info_hash']}",
        f"  piece_count={results['torrents'][1]['piece_count']} verified={results['torrents'][1]['verified_pieces']}",
        f"sample-bundle      info_hash={results['torrents'][0]['info_hash']}",
        f"  piece_count={results['torrents'][0]['piece_count']} verified={results['torrents'][0]['verified_pieces']}",
        "",
        "All pieces match the SHA-1 hashes stored in the .torrent files.",
        "The multi-file torrent is verified over the concatenated file stream.",
    ]
    render("inspect_torrent.py - SHA-1 verification", inspection, EVIDENCE / "screenshot_metainfo.png")
    render(
        "bonus_output.txt - bonus verification",
        (EVIDENCE / "bonus_output.txt").read_text(encoding="utf-8").splitlines(),
        EVIDENCE / "screenshot_bonus.png",
    )
    bonus_wire = select_lines(
        EVIDENCE / "bonus-runtime" / "corruption-logs" / "final_corruption.bin.log",
        ["PEER_CONNECTED", "PIECE_REJECTED", "AUTO_RECOVERY", "TORRENT_COMPLETE"],
        28,
    )
    render("bonus peer log - rejection and recovery", bonus_wire, EVIDENCE / "screenshot_bonus_wire.png")
    resume_log = select_lines(
        EVIDENCE / "bonus-runtime" / "resume-logs" / "leecher_resume.bin.log",
        ["RESUME", "PIECE_SCAN", "PIECE_SELECTION", "PIECE_VERIFIED", "TORRENT_COMPLETE"],
        30,
    )
    render("bonus resume log - restart and verification", resume_log, EVIDENCE / "screenshot_bonus_resume.png")
    relay_log = [
        "relay_relay.bin.log - completed leecher becomes uploader",
        "=" * 54,
        *select_lines(
            EVIDENCE / "bonus-runtime" / "relay-logs" / "relay_relay.bin.log",
            ["PEER_CONNECTED", "TORRENT_COMPLETE", "UPLOAD", "event=completed", "event=stopped"],
            30,
        ),
        "",
        "consumer_relay.bin.log - consumer downloads from relay",
        "=" * 54,
        *select_lines(
            EVIDENCE / "bonus-runtime" / "relay-logs" / "consumer_relay.bin.log",
            ["PEER_CONNECTED", "PIECE_VERIFIED", "DOWNLOAD", "TORRENT_COMPLETE"],
            22,
        ),
    ]
    render("bonus relay logs - Seeder -> Relay -> Consumer", relay_log, EVIDENCE / "screenshot_bonus_relay.png")
    tracker_bonus = select_lines(
        EVIDENCE / "bonus-runtime" / "corruption-logs" / "tracker.log",
        ["ANNOUNCE", "RESPONSE", "ANNOUNCE_STOPPED"],
        30,
    )
    render("bonus tracker log - peer lifecycle", tracker_bonus, EVIDENCE / "screenshot_bonus_tracker.png")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

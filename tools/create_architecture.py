"""Create the architecture figure used by the report."""

from __future__ import annotations

from pathlib import Path

import matplotlib.pyplot as plt
from matplotlib.patches import FancyBboxPatch, FancyArrowPatch

ROOT = Path(__file__).resolve().parents[1]


def box(ax, x, y, width, height, title, body, color):
    patch = FancyBboxPatch((x, y), width, height, boxstyle="round,pad=0.02,rounding_size=0.025", linewidth=1.8, edgecolor=color, facecolor="#f7f9fc")
    ax.add_patch(patch)
    ax.text(x + width / 2, y + height - 0.08, title, ha="center", va="top", fontsize=13, fontweight="bold", color="#17324d")
    ax.text(x + width / 2, y + height / 2 - 0.02, body, ha="center", va="center", fontsize=10.5, color="#263238", linespacing=1.5)


def main() -> int:
    fig, ax = plt.subplots(figsize=(13.5, 7.2), dpi=160)
    ax.set_xlim(0, 13.5)
    ax.set_ylim(0, 7.2)
    ax.axis("off")
    ax.set_facecolor("white")
    box(ax, 4.55, 4.85, 4.4, 1.35, "Tracker Web Service", "ThreadingHTTPServer\n/announce -> bencoded response\npeer registry + liveness", "#286090")
    box(ax, 0.55, 1.15, 3.75, 2.05, "Seeder Peer", "PeerNode\nTorrentSession x 2\nBitfield: all pieces\nUpload over TCP", "#2e8b57")
    box(ax, 9.2, 1.15, 3.75, 2.05, "Leecher Peer", "PeerNode\nTorrentSession x 2\nBitfield: missing pieces\nDownload + SHA-1 verify", "#b5651d")
    box(ax, 4.6, 0.35, 4.3, 1.45, "Shared Modules", "strict bencode\nmetainfo + info_hash\npiece store + event logger", "#6a4c93")
    for start, end in [((2.45, 3.2), (5.2, 4.85)), ((11.05, 3.2), (8.3, 4.85))]:
        ax.add_patch(FancyArrowPatch(start, end, arrowstyle="<->", mutation_scale=18, linewidth=1.7, color="#286090"))
    ax.text(3.55, 4.07, "HTTP GET /announce", ha="center", va="center", fontsize=10, color="#286090", rotation=28)
    ax.text(9.95, 4.07, "HTTP GET /announce", ha="center", va="center", fontsize=10, color="#286090", rotation=-28)
    ax.add_patch(FancyArrowPatch((4.3, 2.1), (9.2, 2.1), arrowstyle="<->", mutation_scale=18, linewidth=2.2, color="#b5651d"))
    ax.text(6.75, 2.33, "TCP handshake + wire messages", ha="center", va="center", fontsize=10.5, color="#8a4a11", fontweight="bold")
    for x in [2.45, 11.05]:
        ax.add_patch(FancyArrowPatch((x, 1.15), (x, 1.0), arrowstyle="-|>", mutation_scale=13, linewidth=1.3, color="#6a4c93"))
    ax.text(6.75, 6.73, "BitTorrent final project implementation", ha="center", va="center", fontsize=17, fontweight="bold", color="#17324d")
    fig.tight_layout(pad=0.5)
    output = ROOT / "evidence" / "architecture.png"
    output.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(output, bbox_inches="tight")
    plt.close(fig)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


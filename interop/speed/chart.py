"""Draws the chart of the README from what `run.py --linux --cores 1 --json FILE perf` wrote: `python3 chart.py FILE NAME`.

It shows the commit or checkout NAME, such as `bquic@1631634`, as bquic, with a server on one core. It writes
`perf-light.svg` and `perf-dark.svg` to this folder, and prints the medians as a table.
"""

import json
import pathlib
import statistics
import sys

HERE = pathlib.Path(__file__).resolve().parent
SERVERS = [("msquic", "msquic"), ("quinn", "quinn"), ("s2n-quic", "s2n-quic"), ("quic-go", "quic-go"), ("tcp", "TCP + TLS 1.3")]
# The case, what it shows, its unit, and how to get that from a run.
PANELS = [
    ("perf-download", "Download, one stream", "Gbit/s", lambda r: r["rate"] / 1e6),
    ("perf-upload", "Upload, one stream", "Gbit/s", lambda r: r["rate"] / 1e6),
    ("handshakes", "New connections", "thousand/s", lambda r: r["rate"] / 1e3),
    ("latency-40", "Requests, 40 at a time", "thousand/s", lambda r: r["rate"] / 1e3),
    ("requests", "Requests, 400 at a time", "thousand/s", lambda r: r["rate"] / 1e3),
    ("latency-1", "One request, lower is better", "µs, median", lambda r: r["latency_us"][0]),
]
# Only in the table.
CPU = ("latency-40", "CPU time for each of 40 at a time", "µs", lambda r: r["server_cpu"] * 1e6 / r["streams"])
COLORS = {
    "light": {"ground": "#ffffff", "text": "#191919", "muted": "#666666", "line": "#d9d9d9", "bquic": "#257de0", "other": "#b3b3b3"},
    "dark": {"ground": "#0d1117", "text": "#efefef", "muted": "#9c9c9c", "line": "#3d444d", "bquic": "#338ced", "other": "#6b6b6b"},
}
WIDTH, PANEL, GAP, NAMES, BAR, STEP, TOP = 880, 272, 32, 96, 14, 22, 44


def label(value: float) -> str:
    return f"{value:.1f}" if value < 50 else f"{value:.0f}"


def draw(medians: list[list[float]], names: list[str], c: dict[str, str]) -> str:
    height = 2 * (TOP + STEP * len(names)) + 36
    summary = "; ".join(f"{title} ({unit}): " + ", ".join(f"{n} {label(v)}" for n, v in zip(names, values)) for (_, title, unit, _), values in zip(PANELS, medians))
    out = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {WIDTH} {height}" width="{WIDTH}" height="{height}" role="img" font-family="system-ui, -apple-system, Segoe UI, Helvetica, Arial, sans-serif" font-size="12">',
        f"<title>{summary}</title>",
        f'<rect width="{WIDTH}" height="{height}" fill="{c["ground"]}"/>',
    ]
    for i, ((_, title, unit, _), values) in enumerate(zip(PANELS, medians)):
        x, y = i % 3 * (PANEL + GAP), i // 3 * (TOP + STEP * len(names) + 28)
        left, room = x + NAMES, PANEL - NAMES - 34
        out.append(f'<text x="{x}" y="{y + 16}" fill="{c["text"]}" font-size="13" font-weight="600">{title}</text>')
        out.append(f'<text x="{x}" y="{y + 32}" fill="{c["muted"]}" font-size="11">{unit}</text>')
        for n, (name, value) in enumerate(zip(names, values)):
            top, w = y + TOP + n * STEP, max(4, room * value / max(values))
            ours = name == "bquic"
            weight = ' font-weight="600"' if ours else ""
            out.append(f'<text x="{left - 8}" y="{top + 11}" text-anchor="end" fill="{c["text" if ours else "muted"]}"{weight}>{name}</text>')
            out.append(f'<path d="M{left} {top}h{w - 4:.1f}a4 4 0 0 1 4 4v{BAR - 8}a4 4 0 0 1 -4 4h-{w - 4:.1f}z" fill="{c["bquic" if ours else "other"]}"/>')
            out.append(f'<text x="{left + w + 6:.1f}" y="{top + 11}" fill="{c["text"]}"{weight}>{label(value)}</text>')
        out.append(f'<path d="M{left} {y + TOP - 4}v{STEP * len(names)}" stroke="{c["line"]}"/>')
    return "\n".join([*out, "</svg>", ""])


def main() -> None:
    file, ours = sys.argv[1:]
    cases = {c["case"]: c["libraries"] for c in json.loads(pathlib.Path(file).read_text())["cases"] if c.get("server_cores") == 1}
    servers = [(ours, "bquic"), *SERVERS]
    medians = []
    for case, _, _, get in [*PANELS, CPU]:
        runs = {name: [r for r in cases[case][key] if "error" not in r] for key, name in servers}
        if failed := [name for name, good in runs.items() if not good]:
            sys.exit(f"No round of {case} worked for {', '.join(failed)}, so there is nothing to draw.")
        medians.append([statistics.median(map(get, good)) for good in runs.values()])
    names = [name for _, name in servers]
    for mode, colors in COLORS.items():
        (HERE / f"perf-{mode}.svg").write_text(draw(medians, names, colors))
    print("| | " + " | ".join(names) + " |\n|" + "---|" * (len(names) + 1))
    for (_, title, unit, _), values in zip([*PANELS, CPU], medians):
        print(f"| {title}, {unit} | " + " | ".join(map(label, values)) + " |")


if __name__ == "__main__":
    main()

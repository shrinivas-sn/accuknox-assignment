"""Read student scores from an API, print the average and save a bar chart.

The assignment names no API, so without --url a small local API is started that
serves sample_scores.json. Any URL returning [{"name": ..., "score": ...}] works.
"""

import argparse
import functools
import json
import sys
import threading
import urllib.request
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import matplotlib

matplotlib.use("Agg")  # draw to a file, no window needed
import matplotlib.pyplot as plt

HERE = Path(__file__).parent


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


def start_sample_api():
    """Serve this folder on a free local port and return the sample data URL."""
    handler = functools.partial(QuietHandler, directory=str(HERE))
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_port}/sample_scores.json"


def fetch_scores(url):
    with urllib.request.urlopen(url, timeout=30) as response:
        records = json.load(response)
    scores = [(str(r["name"]), float(r["score"])) for r in records]
    if not scores:
        raise ValueError("the API returned no students")
    return scores


def average(scores):
    return sum(score for _, score in scores) / len(scores)


def draw_chart(scores, mean, path):
    names, values = zip(*scores)
    fig, ax = plt.subplots(figsize=(8, 4.5))
    ax.bar_label(ax.bar(names, values, color="#4C72B0"))
    ax.axhline(mean, color="#C44E52", linestyle="--", label=f"Average {mean:.1f}")
    ax.set(title="Student scores", ylabel="Score")
    ax.legend(loc="lower right")
    fig.tight_layout()
    fig.savefig(path, dpi=150)
    plt.close(fig)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", help="API returning a JSON list of name and score")
    args = parser.parse_args()

    server, url = (None, args.url) if args.url else start_sample_api()
    try:
        scores = fetch_scores(url)
    except (OSError, ValueError, KeyError, TypeError) as error:
        sys.exit(f"Could not read scores: {error}")
    finally:
        if server:
            server.shutdown()

    mean = average(scores)
    chart = HERE / "scores.png"
    draw_chart(scores, mean, chart)
    print(f"Students: {len(scores)}\nAverage score: {mean:.2f}\nChart saved to {chart.name}")


if __name__ == "__main__":
    main()

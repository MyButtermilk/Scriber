"""Time local podcast reads against disposable synthetic WAL databases."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import sqlite3
import sys
import tempfile
from contextlib import closing
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from statistics import median
from time import perf_counter
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))


def _seed(path: Path, history: Path, per_show: int) -> set[str]:
    epoch = datetime(2026, 12, 1, tzinfo=UTC)
    with closing(sqlite3.connect(path)) as con, con:
        con.executemany(
            """INSERT INTO subscriptions (id,feed_url,title,author,description,website_url,created_at)
               VALUES (?, ?, ?, 'Studio', ?, '', ?)""",
            (
                (
                    f"{i:032x}",
                    f"https://example.invalid/{i}",
                    f"Magazin {i}",
                    "Über uns. " * 60,
                    (epoch - timedelta(days=i)).isoformat(),
                )
                for i in range(100)
            ),
        )

        def episodes():
            active = ("downloading", "transcribing", "summarizing", "queued", "queued", "queued")
            for index in range(100 * per_show):
                show, number = divmod(index, per_show)
                stamp = (epoch - timedelta(days=number, minutes=show)).isoformat()
                identifier = f"{index:032x}"
                status = active[index] if index < len(active) else "completed" if index % 10 < 7 else "available"
                topic = "Rückblick" if number % 21 == 0 else "Aktuelles"
                title = f"{topic} aus dem täglichen Magazin {show} – Hintergrundgespräch und Einordnung, Folge {number}"
                yield (
                    identifier,
                    f"{show:032x}",
                    title,
                    "Ein lokales Gespräch. " * 45,
                    f"https://example.invalid/{identifier}.mp3",
                    stamp,
                    stamp,
                    stamp,
                    status,
                    identifier if status == "completed" else "",
                    stamp if index % 5 else "",
                    stamp if status == "completed" and index % 2 else "",
                    stamp if index % 3 == 0 else "",
                )

        con.executemany(
            """INSERT INTO episodes (
                id,subscription_id,guid,title,description,media_url,extension,published_at,discovered_at,updated_at,
                status,transcript_id,seen_at,read_at,played_at
            ) VALUES (?1,?2,?1,?3,?4,?5,'.mp3',?6,?7,?8,?9,?10,?11,?12,?13)""",
            episodes(),
        )
        con.commit()
        retained = [
            row[0] for row in con.execute("SELECT id FROM episodes WHERE status='completed' ORDER BY id LIMIT 2")
        ]
        con.execute("UPDATE episodes SET downloaded_bytes=42 WHERE id=?", (retained[0],))
        audio = path.parent / "audio"
        audio.mkdir()
        (audio / f"{retained[1]}.mp3").touch()
        con.commit()
        con.execute("ATTACH DATABASE ? AS history", (str(history),))
        con.execute("CREATE TABLE history.transcripts (id TEXT PRIMARY KEY, type TEXT, status TEXT, step TEXT)")
        con.execute("""INSERT INTO history.transcripts SELECT transcript_id, 'file', status, ''
                       FROM episodes WHERE status='completed'""")
    return set(retained)


async def _measure(root: Path, per_show: int, iterations: int) -> dict:
    from src.podcasts.feeds import PodcastHttp
    from src.podcasts.processor import PodcastProcessor
    from src.podcasts.service import PodcastService

    processor = Mock(spec=PodcastProcessor)
    processor.view.return_value = None
    service = PodcastService(root, processor, transport=Mock(spec=PodcastHttp))
    try:
        # Initialize the production schema without starting the scheduler.
        await service.library()
        retained = _seed(service._store.path, root / "history.db", per_show)
        search = partial(service.search_episodes, None, offset=0, query="")
        operations = {
            "library": service.library,
            "firstPage": partial(service.episodes, f"{0:032x}"),
            "unread": partial(search, episode_filter="unread"),
            "title": partial(search, query="RÜCKBLICK", episode_filter="all"),
            "transcript": partial(search, episode_filter="transcript"),
            "cleanup": service._prune_completed_audio,
        }
        timings = {name: [] for name in operations}
        results = {}
        for iteration in range(iterations + 1):
            for name, run in operations.items():
                processor.view.reset_mock()
                start = perf_counter()
                result = await run()
                elapsed = (perf_counter() - start) * 1000
                if name == "cleanup":
                    inspected = [entry.args[0] for entry in processor.view.await_args_list]
                    assert sorted(inspected) == sorted(retained)
                    signature = sorted(inspected)
                elif name == "library":
                    keys = ("id", "episode_count", "completed_count", "new_count", "unread_count", "attention_count")
                    signature = [result["activeCount"], *[[row[k] for k in keys] for row in result["subscriptions"]]]
                else:
                    signature = [result["total"], *[row["id"] for row in result["items"]]]
                if iteration:
                    assert results[name] == signature
                    timings[name].append(elapsed)
                else:
                    results[name] = signature
        assert results["library"][0] == 6 and len(results["library"]) == 101
        assert results["firstPage"][0] == per_show
        assert results["title"][0] == 100 * len(range(0, per_show, 21))
        assert results["transcript"][0] == sum(row[2] for row in results["library"][1:])
        assert results["unread"][0] == sum(row[4] for row in results["library"][1:])
    finally:
        await service.close()
    # Closing the writer checkpoints any outstanding WAL pages before sizing.
    return {
        "episodes": per_show * 100,
        "medianMs": {name: round(median(values), 2) for name, values in timings.items()},
        "resultDigest": hashlib.sha256(json.dumps(results).encode()).hexdigest()[:16],
        "storeBytes": service._store.path.stat().st_size,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--iterations", type=int, default=9, choices=range(1, 21))
    args = parser.parse_args()
    (ROOT / "tmp").mkdir(exist_ok=True)
    measurements = []
    for per_show in (24, 200):
        with tempfile.TemporaryDirectory(dir=ROOT / "tmp", prefix="podcast-benchmark-") as directory:
            root = Path(directory)
            history = root / "history.db"
            # The controller resolves its database once at import. Rebind it
            # for each fixture so the second size never reads the first one.
            with (
                patch.dict(os.environ, SCRIBER_DATA_DIR=directory, SCRIBER_DATABASE_PATH=str(history)),
                patch("src.database._DB_PATH", history),
            ):
                measurements.append(asyncio.run(_measure(root, per_show, args.iterations)))
    print(
        json.dumps(
            {
                "python": sys.version.split()[0],
                "sqlite": sqlite3.sqlite_version,
                "iterations": args.iterations,
                "measurements": measurements,
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()

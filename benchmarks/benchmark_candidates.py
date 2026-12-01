#!/usr/bin/env python3
"""Measure cold and cached candidate-ranking latency for a synthetic vocabulary."""

import argparse
import json
import statistics
import sys
import time
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pronunciation_mapper import PronunciationMapper  # noqa: E402


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--terms", type=int, default=10_000)
    parser.add_argument("--repeats", type=int, default=20)
    parser.add_argument("--query", default="써비스09999")
    return parser.parse_args()


def validate_args(args):
    if args.terms < 1:
        raise SystemExit("--terms must be at least 1")
    if args.repeats < 1:
        raise SystemExit("--repeats must be at least 1")


def milliseconds(started):
    return (time.perf_counter() - started) * 1000


def main():
    args = parse_args()
    validate_args(args)
    vocabulary = [f"service_{index:05d}" for index in range(args.terms)]

    started = time.perf_counter()
    mapper = PronunciationMapper(vocabulary)
    build_ms = milliseconds(started)

    mapper.clear_candidate_cache()
    started = time.perf_counter()
    first_result = mapper.rank_candidates(args.query, limit=5)
    cold_ms = milliseconds(started)

    cached_samples = []
    for _ in range(args.repeats):
        started = time.perf_counter()
        mapper.rank_candidates(args.query, limit=5)
        cached_samples.append(milliseconds(started))

    cache_info = mapper.candidate_cache_info()
    print(
        json.dumps(
            {
                "term_count": args.terms,
                "repeats": args.repeats,
                "build_ms": round(build_ms, 3),
                "cold_query_ms": round(cold_ms, 3),
                "cached_query_median_ms": round(statistics.median(cached_samples), 3),
                "cache_hits": cache_info.hits,
                "cache_misses": cache_info.misses,
                "top_candidate": first_result[0][0] if first_result else None,
            },
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()

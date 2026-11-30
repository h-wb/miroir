"""Run the test suite with one test class per worker process at a time.

A class keeps its fixtures: its setUpClass (a disposable Postgres, a Prefect
harness) runs once in the worker that runs the class, as in a serial run.
Classes with the most tests start first. Each class's output, unittest's report
included, is kept and shown only when the class fails.

    uv run --locked python -m scripts.test            # one worker per CPU
    uv run --locked python -m scripts.test -j 2 tests
"""

import argparse
import multiprocessing
import os
import sys
import tempfile
import time
import unittest
from collections.abc import Iterator
from concurrent.futures import ProcessPoolExecutor, as_completed
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass


@dataclass
class Outcome:
    name: str
    run: int
    failed: int
    skipped: int
    seconds: float
    output: str


def cases(suite: unittest.TestSuite) -> Iterator[unittest.TestCase]:
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            yield from cases(test)
        else:
            yield test


def classes(
    start: str, top: str | None
) -> tuple[list[tuple[str, list[str]]], list[unittest.TestCase]]:
    """The discovered tests by class, as names a worker can load again, and the
    modules that failed to load, as unittest reports them."""
    grouped: dict[str, list[str]] = {}
    broken: list[unittest.TestCase] = []
    for case in cases(unittest.defaultTestLoader.discover(start, top_level_dir=top)):
        kind = type(case)
        if kind.__module__ == "unittest.loader":  # an import or discovery error
            broken.append(case)
            continue
        grouped.setdefault(f"{kind.__module__}.{kind.__qualname__}", []).append(
            case.id()
        )
    return sorted(grouped.items(), key=lambda item: -len(item[1])), broken


def prepare(paths: list[str]) -> None:
    sys.path[:0] = [path for path in paths if path not in sys.path]


def run_class(name: str, ids: list[str]) -> Outcome:
    """Run one class's tests here, its stdout and stderr captured, children's too."""
    started = time.monotonic()
    with tempfile.TemporaryFile("w+", encoding="utf-8", errors="replace") as log:
        sys.stdout.flush()
        sys.stderr.flush()
        saved = os.dup(1), os.dup(2)
        os.dup2(log.fileno(), 1)
        os.dup2(log.fileno(), 2)
        try:
            suite = unittest.defaultTestLoader.loadTestsFromNames(ids)
            result = unittest.TextTestRunner(stream=sys.stderr, verbosity=2).run(suite)
        finally:
            sys.stdout.flush()
            sys.stderr.flush()
            os.dup2(saved[0], 1)
            os.dup2(saved[1], 2)
            os.close(saved[0])
            os.close(saved[1])
        log.seek(0)
        output = log.read()
    failed = len(result.failures) + len(result.errors)
    failed += len(result.unexpectedSuccesses)
    return Outcome(
        name,
        result.testsRun,
        failed,
        len(result.skipped),
        time.monotonic() - started,
        output,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("start", nargs="?", default="tests")
    parser.add_argument("-t", "--top-level-directory", dest="top")
    parser.add_argument(
        "-j",
        "--jobs",
        type=int,
        default=len(os.sched_getaffinity(0)),
        help="worker processes (default: one per CPU)",
    )
    args = parser.parse_args(argv)

    started = time.monotonic()
    work, broken = classes(args.start, args.top)
    total = sum(len(ids) for _, ids in work)
    print(f"{total} tests in {len(work)} classes, {args.jobs} workers", flush=True)
    if broken:
        unittest.TextTestRunner(verbosity=2).run(unittest.TestSuite(broken))
    paths = [os.path.abspath(args.top or args.start), os.getcwd()]
    failures: list[Outcome] = []
    run = skipped = 0
    with ProcessPoolExecutor(
        max_workers=args.jobs,
        mp_context=multiprocessing.get_context("forkserver"),
        initializer=prepare,
        initargs=(paths,),
    ) as pool:
        pending = {pool.submit(run_class, name, ids): name for name, ids in work}
        for future in as_completed(pending):
            try:
                outcome = future.result()
            except BrokenProcessPool as error:  # a dead worker takes its class
                outcome = Outcome(pending[future], 0, 1, 0, 0.0, repr(error))
            run += outcome.run
            skipped += outcome.skipped
            status = "FAIL" if outcome.failed else "ok"
            print(
                f"{status:4} {outcome.seconds:7.1f}s  {outcome.name} ({outcome.run})",
                flush=True,
            )
            if outcome.failed:
                failures.append(outcome)

    for outcome in failures:
        print(f"\n{'=' * 70}\n{outcome.name}\n{'=' * 70}\n{outcome.output}")
    elapsed = time.monotonic() - started
    print(f"\nRan {run} tests in {elapsed:.1f}s, {skipped} skipped")
    if failures or broken:
        print(f"FAILED: {len(failures)} classes, {len(broken)} modules not loaded")
        return 1
    print("OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())

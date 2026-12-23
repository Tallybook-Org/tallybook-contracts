#!/usr/bin/env python3
"""Fails if docs/src/contracts/threat-model.md names a test that doesn't exist.

The threat model backs every security promise with a test, written as
`<crate>::<test path>`, for example
`price-book::test::publish::unauthorized_caller_is_rejected`. A test that
is renamed or deleted would leave its promise unproven while the page
still reads as proven, so this script compares every name on the page
with `cargo test -- --list` for that crate.

Usage:
    python3 scripts/check-threat-model.py            # runs cargo test -- --list
    python3 scripts/check-threat-model.py --selftest

Needs the contracts built first (`make build`), because statement-registry
imports the price-book wasm at compile time.
"""
import pathlib
import re
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
PAGE = ROOT / "docs" / "src" / "contracts" / "threat-model.md"
CRATES = ("price-book", "statement-registry")
NAME = re.compile(r"`(" + "|".join(CRATES) + r")::([a-z0-9_:]+)`")


def named_tests(text):
    """Returns {crate: set of test paths} named on the page."""
    found = {crate: set() for crate in CRATES}
    for crate, path in NAME.findall(text):
        found[crate].add(path)
    return found


def listed_tests(listing):
    """Parses `cargo test -- --list` output into a set of test paths."""
    return {line[: -len(": test")] for line in listing.splitlines() if line.endswith(": test")}


def missing(named, listed):
    """Returns sorted '<crate>::<path>' names that the listing lacks."""
    return sorted(
        f"{crate}::{path}" for crate, paths in named.items() for path in paths if path not in listed[crate]
    )


def cargo_list(crate):
    result = subprocess.run(
        ["cargo", "test", "--locked", "--quiet", "--package", crate, "--", "--list"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        sys.exit(f"cargo test --list failed for {crate}:\n{result.stderr}")
    return listed_tests(result.stdout)


def selftest():
    page = (
        "- `price-book::test::publish::a`\n"
        "- `statement-registry::test::anchor::b` and `statement-registry::test::anchor::c`\n"
        "- `other-crate::test::x` is not a crate this page covers\n"
    )
    named = named_tests(page)
    assert named == {
        "price-book": {"test::publish::a"},
        "statement-registry": {"test::anchor::b", "test::anchor::c"},
    }, named
    listing = "test::anchor::b: test\ntest::anchor::c: test\n\n2 tests, 0 benchmarks\n"
    listed = {"price-book": listed_tests("test::publish::a: test\n"), "statement-registry": listed_tests(listing)}
    assert missing(named, listed) == [], missing(named, listed)
    listed["statement-registry"].discard("test::anchor::c")
    assert missing(named, listed) == ["statement-registry::test::anchor::c"]
    print("selftest ok")


def main():
    if sys.argv[1:] == ["--selftest"]:
        selftest()
        return 0
    named = named_tests(PAGE.read_text(encoding="utf-8"))
    total = sum(len(paths) for paths in named.values())
    if total == 0:
        sys.exit(f"{PAGE.relative_to(ROOT)} names no tests; the pattern or the page is wrong")
    gone = missing(named, {crate: cargo_list(crate) for crate in CRATES})
    if gone:
        print(f"{PAGE.relative_to(ROOT)} names tests that don't exist:", file=sys.stderr)
        for name in gone:
            print(f"  {name}", file=sys.stderr)
        return 1
    print(f"threat model: all {total} named tests exist")
    return 0


if __name__ == "__main__":
    sys.exit(main())

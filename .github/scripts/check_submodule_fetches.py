#!/usr/bin/env python3
"""Best-effort check that upstream gitlink commits can be fetched."""

import configparser
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path


def git(*args, cwd=None):
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, text=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=25,
    ).stdout


def check_one(item):
    path, sha, url = item
    try:
        with tempfile.TemporaryDirectory(prefix="angle-submodule-check-") as tmp:
            git("init", "--bare", tmp)
            git("-C", tmp, "fetch", "--no-tags", "--depth=1", url, sha)
        return path, sha, True, ""
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
        detail = getattr(error, "stderr", "") or str(error)
        return path, sha, False, detail.strip().splitlines()[-1]


def check_commit(root, commit, failed_hashes=None):
    failed_hashes = failed_hashes if failed_hashes is not None else set()
    modules = configparser.ConfigParser()
    modules.read(root / ".gitmodules", encoding="utf-8")
    urls = {section.split('"', 2)[1]: data.get("url")
            for section, data in modules.items() if section.startswith("submodule ")}
    entries = git("ls-tree", "-r", "-z", commit, cwd=root).split("\0")
    checks = []
    for entry in entries:
        if not entry:
            continue
        metadata, path = entry.split("\t", 1)
        mode, kind, sha = metadata.split()
        if mode != "160000" or kind != "commit":
            continue
        url = urls.get(path)
        if sha in failed_hashes:
            print(f"Skipping known-unavailable submodule hash: {path} {sha}")
            return False
        if url:
            checks.append((path, sha, url))
        else:
            print(f"::warning::No .gitmodules URL for submodule {path} ({sha})")

    failed = 0
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(check_one, item) for item in checks]
        for future in as_completed(futures):
            path, sha, ok, detail = future.result()
            if ok:
                print(f"Submodule fetch verified: {path} {sha}")
            else:
                failed += 1
                failed_hashes.add(sha)
                print(f"::warning::Submodule fetch unavailable: {path} {sha}: {detail}")
    print(f"Submodule fetch check for {commit}: {len(checks) - failed}/{len(checks)} available")
    return failed == 0


def main():
    root = Path(__file__).resolve().parents[2]
    commit = sys.argv[1]
    check_commit(root, commit)


if __name__ == "__main__":
    main()

"""Finds every company in boards.json that has a job in Karnataka, or a remote job
open to India, right now.

Writes them to companies.json, which watcher.py then checks every 10 minutes.
Runs once a week because it has to look at every company once.
"""
import json
import sys
import urllib.error
from concurrent.futures import ThreadPoolExecutor

from watcher import BASE, COMPANIES_FILE, CONFIG_FILE, area, fetch

WORKERS_PER_SOURCE = 8


def check(source, slug, config):
    """True/False = has/has no suitable job, None = could not check."""
    try:
        return any(area(j, config) for j in fetch(source, slug))
    except urllib.error.HTTPError as error:
        return False if error.code in (404, 410) else None
    except Exception:
        return None


def main():
    config = json.loads(CONFIG_FILE.read_text())
    boards = json.loads((BASE / "boards.json").read_text(encoding="utf-8"))
    old = json.loads(COMPANIES_FILE.read_text()) if COMPANIES_FILE.exists() else {}

    # One small pool per source, so no single API gets too many requests at once
    pools = {s: ThreadPoolExecutor(WORKERS_PER_SOURCE) for s in boards}
    futures = {
        s: {slug: pools[s].submit(check, s, slug, config) for slug in names}
        for s, names in boards.items()
    }

    found, unchecked, total = {}, 0, 0
    for source, results in futures.items():
        found[source] = {}
        for slug, future in results.items():
            result = future.result()
            total += 1
            unchecked += result is None
            # If a company could not be checked, keep it when it was found earlier
            if result or (result is None and slug in old.get(source, {})):
                found[source][slug] = boards[source][slug]
        print(f"{source}: {len(found[source])} of {len(results)} have Karnataka or remote jobs", flush=True)

    print(f"{total} companies checked, {unchecked} could not be checked")
    if unchecked > total / 2:
        sys.exit("More than half could not be checked, companies.json not changed")
    COMPANIES_FILE.write_text(json.dumps(found, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()

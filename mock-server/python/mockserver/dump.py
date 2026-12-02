"""Run requests through the engine and print the results as JSON (used by scripts/parity.mjs).

Usage: python -m mockserver.dump <spec> <requests.json>
requests.json is a list of {"method", "path", "query", "headers", "bodyText"} objects.
"""

import json
import sys

from .engine import MockEngine, MockRequest
from .spec import load_spec


def main(argv):
    spec_path, requests_path = argv
    engine = MockEngine(load_spec(spec_path))
    with open(requests_path, encoding="utf-8") as fh:
        requests = json.load(fh)
    out = []
    for item in requests:
        body = item.get("bodyText")
        result = engine.handle(MockRequest(
            method=item["method"],
            path=item["path"],
            query=[tuple(pair) for pair in item.get("query", [])],
            headers=item.get("headers", {}),
            body=body.encode("utf-8") if body is not None else None,
        ))
        out.append({"status": result.status, "headers": result.headers, "body": result.body})
    json.dump(out, sys.stdout, ensure_ascii=False)


if __name__ == "__main__":
    main(sys.argv[1:])

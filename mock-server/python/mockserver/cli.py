"""Command line entry point: `python -m mockserver spec.yaml` or `uapi-mock-py spec.yaml`."""

import argparse
import sys

from .schema import SpecError

EPILOG = """Per-request control
  Prefer: code=404               Return the documented 404 response
  Prefer: example=notFound       Return a named example
  Prefer: dynamic=true           Random data for this request
  ?__code=404&__example=...      Same, as query parameters (handy in a browser)

Admin
  GET /__mock/health   GET /__mock/routes   GET /__mock/spec"""


def build_parser():
    parser = argparse.ArgumentParser(
        prog="uapi-mock-py",
        description="Serve fake responses from an OpenAPI 3 spec (FastAPI implementation).",
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("spec", help="spec file (.yaml/.json) or http(s) URL")
    parser.add_argument("-p", "--port", type=int, default=4010, help="port (default 4010)")
    parser.add_argument("--host", default="127.0.0.1", help="interface to bind (default 127.0.0.1)")
    parser.add_argument("--seed", default="mock", help='seed for generated data (default "mock"); same seed → same data')
    parser.add_argument("--dynamic", action="store_true", help="random data on every request")
    parser.add_argument("--delay", type=float, default=0, help="add latency (ms) to every response")
    parser.add_argument("--cors-origin", default="*", help='Access-Control-Allow-Origin value (default "*")')
    parser.add_argument("--no-cors", action="store_true", help="do not send CORS headers")
    parser.add_argument("--no-validate", action="store_true", help="do not validate requests against the spec")
    parser.add_argument("--no-auth", action="store_true", help="do not enforce security requirements")
    parser.add_argument("--no-watch", action="store_true", help="do not reload when the spec file changes")
    parser.add_argument("-q", "--quiet", action="store_true", help="do not log requests")
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if not 0 <= args.port <= 65535:
        print(f"uapi-mock-py: invalid --port {args.port}", file=sys.stderr)
        return 1
    if args.delay < 0:
        print(f"uapi-mock-py: invalid --delay {args.delay}", file=sys.stderr)
        return 1

    import uvicorn  # imported late so --help works without the server deps

    from .app import EngineHolder, create_app

    try:
        holder = EngineHolder(args.spec, {
            "seed": args.seed,
            "dynamic": args.dynamic,
            "validate": not args.no_validate,
            "auth": not args.no_auth,
            "cors_origin": "" if args.no_cors else args.cors_origin,
        })
    except (SpecError, OSError) as err:
        print(f"uapi-mock-py: {err}", file=sys.stderr)
        return 1

    engine = holder.engine
    host = f"[{args.host}]" if ":" in args.host else args.host
    print(f'Mock server for "{engine.compiled.title}" {engine.compiled.version} ({len(engine.routes)} routes)')
    base = f"   (base path {engine.base_path} is also accepted)" if engine.base_path else ""
    print(f"→ http://{host}:{args.port}{base}")
    print("  Prefer: code=404 | example=<name> | dynamic=true   ·   GET /__mock/routes", flush=True)

    app = create_app(holder, delay_ms=args.delay, watch=not args.no_watch, quiet=args.quiet)
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
    return 0

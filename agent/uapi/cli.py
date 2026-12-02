"""`uapi` command line: init, sync, list, export, import, serve, target, doctor."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import FORMAT_VERSION, PARSER_VERSION, __version__
from . import adapters as adapter_registry
from .config import add_target, init_project, is_local_url, load_config, save_config
from .export import dump
from .importer import SpecError, is_url, load_spec, probe
from .store import LockError, find_root, load_registry
from .sync import SyncReport, build_openapi, sync

_METHOD_COLORS = {"GET": "32", "POST": "33", "PUT": "34", "PATCH": "36", "DELETE": "31"}


def _c(code: str, text: str) -> str:
    return f"\033[{code}m{text}\033[0m" if sys.stdout.isatty() else text


def _root(args) -> Path:
    if getattr(args, "root", None):
        return Path(args.root).resolve()
    found = find_root(Path.cwd())
    if not found:
        raise SystemExit("No .universal-api/ found here or in a parent directory. Run `uapi init` first.")
    return found


def _print_report(rep: SyncReport, verbose: bool = False) -> None:
    fw = ", ".join(rep.frameworks) or "none detected"
    print(f"Synced in {rep.duration_ms} ms: {rep.endpoints} endpoints "
          f"(frameworks: {fw}; files: {rep.files_seen} seen, {rep.parsed} parsed, {rep.reused} cached)")
    for note in rep.notes:
        print(f"  note: {note}")
    d = rep.diff
    for k, sym, col in (("added", "+", "32"), ("removed", "-", "31"), ("changed", "~", "33")):
        for ep in d[k]:
            print(_c(col, f"  {sym} {ep}"))
    if not any(d.values()):
        print("  no endpoint changes")
    if rep.warnings:
        shown = rep.warnings if verbose else rep.warnings[:10]
        print(f"  {len(rep.warnings)} warning(s):")
        for w in shown:
            print(f"    ! {w}")
        if len(shown) < len(rep.warnings):
            print("    … run with -v to see all")


# ---------------------------------------------------------------------------
# commands
# ---------------------------------------------------------------------------

def cmd_init(args) -> int:
    root = Path(args.root or ".").resolve()
    cfg, created = init_project(root)
    print(("Created" if created else "Using existing") + f" {root / '.universal-api'}")
    if args.target:
        t = add_target(cfg, args.target)
        print(f"Target {t['name']}: {t['url']}")
        if not args.no_probe:
            _probe_into(cfg, t["url"])
        save_config(root, cfg)
    rep = sync(root, full=True, refresh_remote=True)
    _print_report(rep, args.verbose)
    reg, _ = load_registry(root)
    if not cfg.get("targets") and reg.get("detectedPort"):
        print(f"Detected port {reg['detectedPort']}. Add it with: uapi target add http://localhost:{reg['detectedPort']}")
    print("Next: `uapi list`, `uapi serve` (explorer), `uapi export`.")
    return 0


def _probe_into(cfg: dict, base_url: str) -> bool:
    try:
        found = probe(base_url)
    except SpecError as e:
        print(f"  live spec probe skipped: {e}")
        return False
    if not found:
        print(f"  no live OpenAPI spec found on {base_url} (static discovery only)")
        return False
    url, _ = found
    if not any((i.get("location") if isinstance(i, dict) else i) == url for i in cfg.get("imports", [])):
        cfg.setdefault("imports", []).append({"location": url})
    print(f"  found live spec: {url}")
    return True


def cmd_sync(args) -> int:
    root = _root(args)
    try:
        rep = sync(root, full=args.full, refresh_remote=args.refresh)
    except LockError as e:
        print(e, file=sys.stderr)
        return 1
    _print_report(rep, args.verbose)
    return 0


def cmd_import(args) -> int:
    root = Path(args.root).resolve() if args.root else (find_root(Path.cwd()) or Path.cwd().resolve())
    cfg, _ = init_project(root)
    loc = args.location
    try:
        load_spec(loc, root)
    except SpecError as e:
        if not is_url(loc):
            print(f"error: {e}", file=sys.stderr)
            return 1
        print(f"{e}; probing well-known spec paths on {loc} …")
        if not _probe_into(cfg, loc):
            return 1
        save_config(root, cfg)
    else:
        if not is_url(loc):
            p = Path(loc)
            loc = str(p.resolve().relative_to(root)) if p.resolve().is_relative_to(root) else str(p.resolve())
        if not any((i.get("location") if isinstance(i, dict) else i) == loc for i in cfg.get("imports", [])):
            cfg.setdefault("imports", []).append({"location": loc})
        save_config(root, cfg)
        print(f"Imported {loc}")
    rep = sync(root, refresh_remote=True)
    _print_report(rep, args.verbose)
    return 0


def cmd_list(args) -> int:
    root = _root(args)
    reg, _ = load_registry(root)
    eps = reg.get("endpoints", [])
    if args.method:
        eps = [e for e in eps if e["method"] == args.method.upper()]
    if args.tag:
        eps = [e for e in eps if args.tag in e.get("tags", [])]
    if args.search:
        q = args.search.lower()
        eps = [e for e in eps if q in e["id"].lower() or q in (e.get("summary") or "").lower()]
    if args.json:
        print(json.dumps(eps, indent=2, ensure_ascii=False))
        return 0
    if not eps:
        print("No endpoints." + ("" if reg.get("lastSyncAt") else " Run `uapi sync`."))
        return 0
    width = max(len(e["path"]) for e in eps)
    for e in eps:
        m = e["method"]
        auth = "🔒" if (e.get("auth") or {}).get("required") else "  "
        flags = []
        if not e.get("mounted", True):
            flags.append("unmounted")
        if e.get("conditional"):
            flags.append("conditional")
        if e.get("deprecated"):
            flags.append("deprecated")
        if e.get("warnings"):
            flags.append(f"{len(e['warnings'])} warning(s)")
        src = e.get("source") or {}
        where = f"{src['file']}:{src.get('line')}" if src.get("file") else (src.get("location") or "").rstrip("/").rsplit("/", 1)[-1]
        print(f"{_c(_METHOD_COLORS.get(m, '37'), m.ljust(7))} {e['path'].ljust(width)} {auth} "
              f"{(e.get('summary') or '')[:40]:40} {_c('2', where)} {_c('33', ' '.join(flags))}")
    print(f"\n{len(eps)} endpoint(s). Last sync: {reg.get('lastSyncAt')}")
    return 0


def cmd_export(args) -> int:
    root = _root(args)
    reg, _ = load_registry(root)
    doc = build_openapi(root, reg, load_config(root), include_unmounted=args.include_unmounted)
    text = dump(doc, args.format)
    if args.output:
        Path(args.output).write_text(text, encoding="utf-8")
        print(f"Wrote {args.output} ({len(doc['paths'])} paths)")
    else:
        sys.stdout.write(text)
    return 0


def cmd_serve(args) -> int:
    from .server import serve
    root = _root(args)
    if not args.no_sync:
        try:
            _print_report(sync(root), args.verbose)
        except LockError as e:
            print(f"warning: {e}; showing the last saved registry")
    serve(root, port=args.port, open_browser=not args.no_open)
    return 0


def cmd_target(args) -> int:
    root = _root(args)
    cfg = load_config(root)
    if args.action == "add":
        try:
            t = add_target(cfg, args.url, args.name, production=args.production, insecure_tls=args.insecure)
        except ValueError as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
        save_config(root, cfg)
        print(f"Added target {t['name']}: {t['url']}" + (" [production]" if t["production"] else ""))
        if args.probe and _probe_into(cfg, t["url"]):
            save_config(root, cfg)
            _print_report(sync(root, refresh_remote=True))
    elif args.action == "remove":
        before = len(cfg.get("targets", []))
        cfg["targets"] = [t for t in cfg.get("targets", []) if t.get("name") != args.name]
        save_config(root, cfg)
        print("Removed." if len(cfg["targets"]) < before else f"No target named {args.name!r}.")
    else:
        for t in cfg.get("targets", []):
            tag = " [production]" if t.get("production") else ("" if is_local_url(t["url"]) else " [remote]")
            print(f"{t['name']:12} {t['url']}{tag}")
        if not cfg.get("targets"):
            print("No targets. Add one: uapi target add http://localhost:3000")
    return 0


def cmd_doctor(args) -> int:
    print(f"uapi {__version__} (registry format {FORMAT_VERSION}, parser {PARSER_VERSION}), Python {sys.version.split()[0]}")
    ok = True
    for name in adapter_registry.available():
        try:
            adapter_registry.load(name)
            print(f"  adapter {name}: ok")
        except Exception as e:  # noqa: BLE001
            ok = False
            print(f"  adapter {name}: FAILED ({e})")
    root = find_root(Path.cwd()) if not args.root else Path(args.root).resolve()
    if root:
        reg, notes = load_registry(root)
        print(f"  project: {root}")
        print(f"  last sync: {reg.get('lastSyncAt')}, {len(reg.get('endpoints', []))} endpoints, "
              f"{len(reg.get('files', {}))} files cached")
        for n in notes:
            print(f"  note: {n}")
        import httpx
        for t in load_config(root).get("targets", []):
            try:
                httpx.get(t["url"], timeout=3, verify=not t.get("insecureTls"), follow_redirects=False)
                print(f"  target {t['name']} ({t['url']}): reachable")
            except httpx.HTTPError as e:
                print(f"  target {t['name']} ({t['url']}): not reachable ({e.__class__.__name__})")
    else:
        print("  no project here (run `uapi init`)")
    return 0 if ok else 1


# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="uapi", description="Universal API Agent: discover, explore and test your API locally.")
    p.add_argument("--version", action="version", version=f"uapi {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    def common(sp):
        sp.add_argument("--root", help="Project root (default: nearest directory with .universal-api/)")
        sp.add_argument("-v", "--verbose", action="store_true")
        return sp

    sp = common(sub.add_parser("init", help="Set up .universal-api/ and run the first scan"))
    sp.add_argument("--target", help="Backend base URL, e.g. http://localhost:8000 (probes for a live spec)")
    sp.add_argument("--no-probe", action="store_true", help="Do not look for a live OpenAPI spec on --target")
    sp.set_defaults(func=cmd_init)

    sp = common(sub.add_parser("sync", help="Re-scan changed files and update the registry"))
    sp.add_argument("--full", action="store_true", help="Ignore cached facts and re-parse everything")
    sp.add_argument("--refresh", action="store_true", help="Re-fetch imported specs from URLs")
    sp.set_defaults(func=cmd_sync)

    sp = common(sub.add_parser("import", help="Import an OpenAPI/Swagger spec from a file or URL"))
    sp.add_argument("location", help="File path or URL (a base URL is probed for well-known spec paths)")
    sp.set_defaults(func=cmd_import)

    sp = common(sub.add_parser("list", aliases=["ls"], help="List endpoints"))
    sp.add_argument("--method")
    sp.add_argument("--tag")
    sp.add_argument("-s", "--search")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_list)

    sp = common(sub.add_parser("export", help="Print or write the OpenAPI 3.1 contract"))
    sp.add_argument("-f", "--format", choices=["json", "yaml"], default="json")
    sp.add_argument("-o", "--output")
    sp.add_argument("--include-unmounted", action="store_true")
    sp.set_defaults(func=cmd_export)

    sp = common(sub.add_parser("serve", help="Open the local explorer UI"))
    sp.add_argument("-p", "--port", type=int, default=4600)
    sp.add_argument("--no-open", action="store_true", help="Do not open a browser")
    sp.add_argument("--no-sync", action="store_true", help="Skip the sync before starting")
    sp.set_defaults(func=cmd_serve)

    sp = common(sub.add_parser("target", help="Manage the backends the explorer may send requests to"))
    sp.add_argument("action", choices=["add", "remove", "list"])
    sp.add_argument("url", nargs="?")
    sp.add_argument("--name")
    sp.add_argument("--production", action="store_true", help="Always confirm before sending")
    sp.add_argument("--insecure", action="store_true", help="Allow self-signed TLS certificates")
    sp.add_argument("--probe", action="store_true", help="Look for a live OpenAPI spec on this target and import it")
    sp.set_defaults(func=cmd_target)

    sp = common(sub.add_parser("doctor", help="Check the installation and project"))
    sp.set_defaults(func=cmd_doctor)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.cmd == "target":
        if args.action == "add" and not args.url:
            raise SystemExit("usage: uapi target add URL [--name N] [--production] [--insecure] [--probe]")
        if args.action == "remove" and not args.name:
            args.name = args.url
    return args.func(args) or 0


if __name__ == "__main__":
    raise SystemExit(main())

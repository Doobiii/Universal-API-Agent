"""FastAPI adapter, step 2: facts of all files -> endpoints + components.

Router graph: nodes are module-level FastAPI()/APIRouter() instances keyed by
(file, variable); edges come from include_router() (and mount() of a FastAPI
sub-app). Endpoint paths are built by walking every include chain from each
root app, so a router included twice yields both sets of endpoints. Routers
not reachable from any app are emitted with ``mounted: False``.
"""

from __future__ import annotations

import posixpath
import re
from dataclasses import dataclass, field, replace

from ..model import ensure_path_params, new_endpoint, path_params
from .base import ResolveContext, ResolveResult
from .fastapi_index import Index
from .fastapi_ops import VALIDATION_COMPONENTS, Acc, OpBuilder
from .fastapi_schema import SchemaBuilder, last

MAX_INCLUDE_DEPTH = 16
APP_CLASSES = {"FastAPI"}
ROUTER_CLASSES = {"APIRouter"}
GRAPHQL_CLASSES = {"GraphQLRouter", "GraphQL", "GraphQLApp"}
_CONVERTOR_RE = re.compile(r"\{(\w+):[^}]*\}")
_PARAM_ORDER = {"path": 0, "query": 1, "header": 2, "cookie": 3}


@dataclass(frozen=True)
class Chain:
    """Accumulated include context on the way from a root app to a router."""
    prefix: tuple = ()
    tags: tuple = ()
    deps: tuple = ()          # ((file, dependencies-list expr), ...)
    responses: tuple = ()     # ((file, responses-dict expr), ...)
    warnings: tuple = ()
    conditional: bool = False
    mounted: bool = True
    service: str | None = None
    visited: frozenset = field(default_factory=frozenset)


class Resolver:
    def __init__(self, files: dict[str, dict], ctx: ResolveContext):
        self.files = files
        self.ix = Index(files, ctx.all_files)
        self.sb = SchemaBuilder(self.ix)
        self.ops = OpBuilder(self.ix, self.sb)
        self.result = ResolveResult()
        self.nodes: dict[tuple, dict] = {}       # (file, var) -> {"kind", "kw", "line"}
        self.edges: dict[tuple, list] = {}       # parent -> [edge]
        self.routes: dict[tuple, list] = {}      # node -> [(file, route)]
        self.used_validation = False

    # -- entry point -------------------------------------------------------------------------

    def run(self) -> ResolveResult:
        for file, facts in sorted(self.files.items()):
            self.result.warnings.extend(facts.get("warnings", []))
        self._collect_nodes()
        self._collect_routes()
        self._collect_edges()
        self._walk_all()
        self._finish()
        return self.result

    # -- graph construction --------------------------------------------------------------------

    def _collect_nodes(self) -> None:
        for file, facts in sorted(self.files.items()):
            for var, a in facts.get("assigns", {}).items():
                cls = self.ix.call_class_name(file, a["value"])
                if cls in APP_CLASSES | ROUTER_CLASSES | GRAPHQL_CLASSES:
                    kind = "app" if cls in APP_CLASSES else "router" if cls in ROUTER_CLASSES else "graphql"
                    self.nodes[(file, var)] = {"kind": kind, "kw": a["value"].get("kw", {}),
                                               "line": a["line"], "conditional": a.get("conditional", False)}

    def _node_for(self, file: str, e: dict | None):
        sym = self.ix.lookup_expr(file, e)
        if sym and sym[0] == "var" and (sym[1], sym[2]) in self.nodes:
            return (sym[1], sym[2])
        return None

    def _collect_routes(self) -> None:
        for file, facts in sorted(self.files.items()):
            for route in facts.get("routes", []):
                node = self._node_for(file, route.get("target"))
                if node is None:
                    target = (route.get("target") or {}).get("n", "?")
                    self.result.warnings.append(
                        f"{file}:{route['line']}: route on {target!r} skipped: not a known FastAPI app or APIRouter")
                    continue
                self.routes.setdefault(node, []).append((file, route))

    def _collect_edges(self) -> None:
        self.included: set = set()
        for file, facts in sorted(self.files.items()):
            for inc in facts.get("includes", []):
                parent, child = self._node_for(file, inc["parent"]), self._node_for(file, inc["router"])
                if parent is None or child is None:
                    self.result.warnings.append(f"{file}:{inc['line']}: include_router target could not be resolved")
                    continue
                self.edges.setdefault(parent, []).append({"child": child, "file": file, "kw": inc["kw"],
                                                          "line": inc["line"],
                                                          "conditional": inc.get("conditional", False)})
                self.included.add(child)
            for m in facts.get("mounts", []):
                self._mount(file, m)

    def _mount(self, file: str, m: dict) -> None:
        parent, child = self._node_for(file, m["parent"]), self._node_for(file, m["app"])
        path = self.ix.eval_str(file, m["path"]) or "?"
        app_name = (m["app"] or {}).get("n") or (m["app"] or {}).get("call") or "?"
        if child and self.nodes[child]["kind"] == "app" and parent:
            self.edges.setdefault(parent, []).append({"child": child, "file": file, "kw": {"prefix": m["path"]},
                                                      "line": m["line"], "conditional": False, "mount": True})
            self.included.add(child)
        elif (child and self.nodes[child]["kind"] == "graphql") or "graphql" in (path + app_name).lower():
            self.result.unsupported.append({"kind": "graphql", "file": file, "line": m["line"],
                                            "detail": f"GraphQL app mounted at {path}"})
            if child:
                self.included.add(child)
        else:
            self.result.warnings.append(f"{file}:{m['line']}: mounted sub-application {app_name} at {path} not analyzed")

    # -- walking -------------------------------------------------------------------------------

    def _walk_all(self) -> None:
        roots = [n for n, info in sorted(self.nodes.items()) if info["kind"] == "app" and n not in self.included]
        services = self._services(roots)
        reached: set = set()
        for root in roots:
            chain = self._enter(Chain(service=services.get(root, (None,))[0]), root, root[0], {})
            self._walk(root, chain, reached)
        # Routers never included anywhere reachable: report them as unmounted,
        # starting from those no other unreached router includes.
        pending = [n for n in sorted(self.nodes) if n not in reached and self.nodes[n]["kind"] != "app"]
        parents = {n: {p for p, es in self.edges.items() for e in es if e["child"] == n} for n in pending}
        first = [n for n in pending if not parents[n] & set(pending)]
        for node in first + pending:
            if node not in reached:
                chain = Chain(mounted=False, service=self._service_of_file(node[0], services))
                self._walk(node, self._enter(chain, node, node[0], {}), reached)
        for node in sorted(self.nodes):
            if self.nodes[node]["kind"] == "graphql" and node not in reached and node not in self.included:
                self.result.unsupported.append({"kind": "graphql", "file": node[0], "line": self.nodes[node]["line"],
                                                "detail": f"GraphQL router {node[1]} (never included)"})

    def _enter(self, chain: Chain, node, edge_file: str, edge_kw: dict, conditional: bool = False) -> Chain:
        """Chain after including `node` with include_router kwargs `edge_kw`."""
        own = self.nodes[node]["kw"]
        prefix, warnings = list(chain.prefix), list(chain.warnings)
        for f, kw in ((edge_file, edge_kw), (node[0], own)):
            if "prefix" in kw:
                value = self.ix.eval_str(f, kw["prefix"])
                if value is None:
                    warnings.append(f"{f}: router prefix {_show(kw['prefix'])} could not be resolved statically; "
                                    "path shown without it")
                else:
                    prefix.append(value)
        tags = [*chain.tags, *self._str_list(edge_file, edge_kw.get("tags")), *self._str_list(node[0], own.get("tags"))]
        deps = [*chain.deps, *((f, kw["dependencies"]) for f, kw in ((edge_file, edge_kw), (node[0], own))
                               if kw.get("dependencies"))]
        resp = [*chain.responses, *((f, kw["responses"]) for f, kw in ((edge_file, edge_kw), (node[0], own))
                                    if kw.get("responses"))]
        return replace(chain, prefix=tuple(prefix), tags=tuple(tags), deps=tuple(deps), responses=tuple(resp),
                       warnings=tuple(warnings), conditional=chain.conditional or conditional,
                       visited=chain.visited | {node})

    def _walk(self, node, chain: Chain, reached: set) -> None:
        reached.add(node)
        kind = self.nodes[node]["kind"]
        if kind == "graphql":
            self.result.unsupported.append({"kind": "graphql", "file": node[0], "line": self.nodes[node]["line"],
                                            "detail": f"GraphQL router at {fastapi_join(*chain.prefix)}"})
            return
        for file, route in self.routes.get(node, []):
            self._emit(file, route, chain)
        for edge in self.edges.get(node, []):
            child = edge["child"]
            if child in chain.visited or len(chain.visited) >= MAX_INCLUDE_DEPTH:
                self.result.warnings.append(f"{edge['file']}:{edge['line']}: include cycle or nesting too deep; skipped")
                continue
            sub = self._enter(chain, child, edge["file"], edge["kw"], edge["conditional"])
            if edge.get("mount"):
                sub = replace(sub, warnings=(*sub.warnings, f"served by mounted sub-application {child[1]} "
                                                            f"({child[0]}); not in the parent app's OpenAPI"))
            self._walk(child, sub, reached)

    # -- services (monorepo) -------------------------------------------------------------------

    @staticmethod
    def _services(roots: list) -> dict:
        """Monorepo: root -> (service name, its directory) when apps live in different dirs."""
        dirs = {r: posixpath.dirname(r[0]).split("/") if posixpath.dirname(r[0]) else [] for r in roots}
        if len({"/".join(p) for p in dirs.values()}) < 2:
            return {}
        parts, common = list(dirs.values()), 0
        while all(len(p) > common for p in parts) and len({p[common] for p in parts}) == 1:
            common += 1
        out = {r: (p[common], "/".join(p[:common + 1])) for r, p in dirs.items() if len(p) > common}
        if len(out) != len(roots) or len({v[0] for v in out.values()}) != len(out):
            return {}
        return out

    @staticmethod
    def _service_of_file(file: str, services: dict) -> str | None:
        for name, directory in services.values():
            if file.startswith(directory + "/"):
                return name
        return None

    # -- endpoints -----------------------------------------------------------------------------

    def _emit(self, file: str, route: dict, chain: Chain) -> None:
        kw = route.get("kw", {})
        if self.ix.eval_const(file, kw.get("include_in_schema")) is False:
            return
        raw = self.ix.eval_str(file, route.get("path"))
        if raw is None:
            self.result.warnings.append(f"{file}:{route['line']}: route path {_show(route.get('path'))} "
                                        "could not be resolved statically; skipped")
            return
        path = _CONVERTOR_RE.sub(r"{\1}", fastapi_join(*chain.prefix, raw))
        if route.get("websocket"):
            self.result.unsupported.append({"kind": "websocket", "file": file, "line": route["line"],
                                            "detail": f"WEBSOCKET {path}"})
            return
        func, func_file = self._route_function(file, route)
        for method in route.get("methods", []):
            self.result.endpoints.append(self._endpoint(method, path, file, route, func, func_file, chain))

    def _route_function(self, file: str, route: dict) -> tuple[dict | None, str]:
        if route.get("func"):
            return route["func"], file
        sym = self.ix.lookup_expr(file, route.get("func_ref"))
        if sym and sym[0] == "func":
            return self.ix.file_facts(sym[1])["functions"][sym[2]], sym[1]
        return None, file

    def _endpoint(self, method: str, path: str, file: str, route: dict, func: dict | None,
                  func_file: str, chain: Chain) -> dict:
        kw = route.get("kw", {})
        names = set(path_params(path))
        acc = Acc()
        for dep_file, deps in chain.deps:
            self.ops.analyze_dependency_list(dep_file, deps, names, acc)
        self.ops.analyze_dependency_list(file, kw.get("dependencies"), names, acc)
        if func:
            self.ops.analyze_function(func_file, func, names, acc)
        doc = (func or {}).get("doc")
        summary = self.ix.eval_str(file, kw.get("summary")) or (doc.strip().splitlines()[0] if doc else None)
        description = self.ix.eval_str(file, kw.get("description")) or (doc.split("\f")[0].strip() if doc else None)
        has_inputs = bool(acc.params or acc.body)
        responses = self.ops.responses(file, func, kw, list(chain.responses), has_inputs)
        self.used_validation |= "422" in responses
        ep = new_endpoint(
            method, path,
            source={"adapter": "fastapi", "file": file, "line": route["line"]},
            summary=summary,
            description=description,
            tags=list(dict.fromkeys([*chain.tags, *self._str_list(file, kw.get("tags"))])),
            operationId=self.ix.eval_str(file, kw.get("operation_id")) or (func or {}).get("name"),
            deprecated=self.ix.eval_const(file, kw.get("deprecated")) is True,
            auth=self.ops.auth_of(acc),
            parameters=sorted(acc.params.values(), key=lambda p: _PARAM_ORDER.get(p["in"], 9)),
            requestBody=self.ops.request_body(acc),
            responses=responses,
            mounted=chain.mounted,
            conditional=bool(route.get("conditional") or chain.conditional),
            service=chain.service,
            warnings=list(chain.warnings),
        )
        if func is None:
            ep["warnings"].append(f"{file}:{route['line']}: handler function not found; parameters unknown")
        ensure_path_params(ep)
        return ep

    def _str_list(self, file: str, e: dict | None) -> list[str]:
        value = self.ix.eval_const(file, e)
        return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []

    # -- finish ----------------------------------------------------------------------------------

    def _finish(self) -> None:
        schemas = self.sb.finalize(self.result.endpoints)
        if self.used_validation:
            schemas.update(VALIDATION_COMPONENTS)
        if schemas:
            self.result.components["schemas"] = schemas
        if self.ops.security_schemes:
            self.result.components["securitySchemes"] = dict(self.ops.security_schemes)
        self.result.warnings.extend(self.sb.warnings)
        ports = [f.get("port") for _, f in sorted(self.files.items()) if f.get("port")]
        self.result.port = ports[0] if ports else None


def fastapi_join(*parts: str) -> str:
    """FastAPI joins prefixes by plain concatenation: ("/users", "/") -> "/users/"."""
    path = re.sub(r"/{2,}", "/", "".join(parts))
    return path if path.startswith("/") else "/" + path


def _show(e: dict | None) -> str:
    if not e:
        return "?"
    return e.get("n") or e.get("call") or repr(e.get("c", e))[:60]


def resolve(files: dict[str, dict], ctx: ResolveContext) -> ResolveResult:
    return Resolver(files, ctx).run()

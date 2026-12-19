"""Living KB indexer: builds docs/kb/kb_manifest.json (modules, classes, functions, HTTP routes, tools).

Usage: python tools/kb_index.py build
"""
import ast
import json
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
BACKEND = ROOT / "backend"
OUT = ROOT / "docs" / "kb" / "kb_manifest.json"
SKIP = {"static", "station_dist", "__pycache__", "models", "firmware"}
ROUTE_RE = re.compile(r"add_(get|post|put|patch|delete)\(\s*\"([^\"]+)\"\s*,\s*self\.(\w+)")


def build() -> dict:
    modules = []
    routes = []
    for p in sorted(BACKEND.rglob("*.py")):
        if SKIP.intersection(p.parts):
            continue
        src = p.read_text(encoding="utf-8")
        tree = ast.parse(src)
        rel = p.relative_to(ROOT).as_posix()
        entry = {"path": rel, "lines": len(src.splitlines()), "doc": (ast.get_docstring(tree) or "").split("\n")[0],
                 "classes": [], "functions": []}
        for n in tree.body:
            if isinstance(n, ast.ClassDef):
                entry["classes"].append({
                    "name": n.name, "line": n.lineno,
                    "methods": [m.name for m in n.body if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef))],
                })
            elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                entry["functions"].append({"name": n.name, "line": n.lineno})
        modules.append(entry)
        for m in ROUTE_RE.finditer(src):
            routes.append({"method": m.group(1).upper(), "path": m.group(2), "handler": m.group(3), "file": rel})
    return {"modules": modules, "routes": routes,
            "stats": {"modules": len(modules), "routes": len(routes),
                      "lines": sum(m["lines"] for m in modules)}}


def write_api_doc(data: dict) -> None:
    from collections import defaultdict
    owner = {}
    for p in (BACKEND / "api").glob("*.py"):
        for n in ast.walk(ast.parse(p.read_text(encoding="utf-8"))):
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                owner[n.name] = p.stem
    by = defaultdict(list)
    for r in data["routes"]:
        by[owner.get(r["handler"], "web_server (core)")].append(r)
    out = ["# 05. HTTP API (контракт для нового Web UI)", "",
           "Сгенерировано из кода командой `python tools/kb_index.py build`. Обработчики лежат в `backend/api/*`.", ""]
    for k in sorted(by):
        out += [f"## {k}", "", "| Метод | Путь | Handler |", "|---|---|---|"]
        out += [f"| {r['method']} | `{r['path']}` | `{r['handler']}` |" for r in by[k]]
        out.append("")
    out.append("> Модуль `debug_and_legacy_routes` содержит маршруты ESP32 OTA / Quasar / PC-стримера только ради старого UI — удалить вместе с ним.")
    (ROOT / "docs" / "kb" / "05_HTTP_API_FOR_NEW_WEB_UI.md").write_text("\n".join(out) + "\n", encoding="utf-8")


if __name__ == "__main__":
    if len(sys.argv) < 2 or sys.argv[1] != "build":
        print(__doc__)
        sys.exit(1)
    data = build()
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    write_api_doc(data)
    print(f"Wrote {OUT}: {data['stats']}")

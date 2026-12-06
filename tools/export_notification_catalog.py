"""Extract exact notification and UI delivery call sites without loading secrets or Django."""

import ast
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NAMES = {
    "_queue_once",
    "broadcast_message",
    "queue_operational_event",
    "send_message_with_keyboard",
    "send_profile_prompt",
    "send_message",
    "send_photo",
    "send_video",
    "send_document",
}


def catalog():
    result = []
    for path in sorted((ROOT / "apps").rglob("*.py")):
        if path.name.startswith("test") or "migrations" in path.parts:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8-sig"))

        def walk(node, function="", conditions=()):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                function = node.name
            if isinstance(node, ast.Call):
                name = (
                    node.func.attr
                    if isinstance(node.func, ast.Attribute)
                    else getattr(node.func, "id", "")
                )
                if name in NAMES:
                    result.append(
                        {
                            "file": path.relative_to(ROOT).as_posix(),
                            "line": node.lineno,
                            "function": function,
                            "delivery": name,
                            "conditions": list(conditions),
                            "arguments": {
                                kw.arg: ast.unparse(kw.value)
                                for kw in node.keywords
                                if kw.arg
                            },
                            "positional": [ast.unparse(arg) for arg in node.args],
                        }
                    )
            for field, value in ast.iter_fields(node):
                if isinstance(value, list):
                    for child in value:
                        if isinstance(child, ast.AST):
                            cond = conditions
                            if isinstance(node, ast.If) and field in {"body", "orelse"}:
                                cond = (
                                    *conditions,
                                    ("NOT " if field == "orelse" else "")
                                    + ast.unparse(node.test),
                                )
                            walk(child, function, cond)
                elif isinstance(value, ast.AST):
                    walk(value, function, conditions)

        walk(tree)
    return result


if __name__ == "__main__":
    target = ROOT / "docs" / "notification-call-sites.json"
    rows = catalog()
    target.write_text(
        json.dumps(rows, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(
        f"Exported {len(rows)} delivery call sites to docs/notification-call-sites.json"
    )

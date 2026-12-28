"""Models: SQL files in models/, run in dependency order.

A model is a file whose name is its table name and whose header may declare
`-- depends: a, b`. Order comes from those declarations, not from file order, so
renaming a file never silently changes what runs first.
"""

from __future__ import annotations

import pathlib
import re
from dataclasses import dataclass

import duckdb

HEADER_RE = re.compile(r"^--\s*(?P<key>depends|name|description):\s*(?P<value>.+?)\s*$")


class ModelError(Exception):
    """A model graph that cannot be ordered, or a model that will not run."""


@dataclass(frozen=True)
class Model:
    name: str
    path: pathlib.Path
    depends: tuple[str, ...]
    sql: str


def _parse(path: pathlib.Path) -> Model:
    name = path.stem
    depends: tuple[str, ...] = ()
    body: list[str] = []
    for line in path.read_text().splitlines():
        match = HEADER_RE.match(line)
        if match and not body:
            if match.group("key") == "depends":
                depends = tuple(d.strip() for d in match.group("value").split(",") if d.strip())
            elif match.group("key") == "name":
                name = match.group("value")
            continue
        body.append(line)
    sql = "\n".join(body).strip().rstrip(";")
    if not sql:
        raise ModelError(f"{path}: no SQL")
    return Model(name=name, path=path, depends=depends, sql=sql)


def discover(models_dir: str | pathlib.Path) -> dict[str, Model]:
    models: dict[str, Model] = {}
    for path in sorted(pathlib.Path(models_dir).glob("*.sql")):
        model = _parse(path)
        if model.name in models:
            raise ModelError(f"two models are named {model.name}")
        models[model.name] = model
    return models


def order(models: dict[str, Model], select: set[str] | None = None) -> list[str]:
    """Topologically sort the models, optionally keeping only what a selection needs."""
    wanted = set(models) if not select else set()
    if select:
        missing = select - set(models)
        if missing:
            raise ModelError(f"no such model: {', '.join(sorted(missing))}")
        stack = list(select)
        while stack:
            name = stack.pop()
            if name in wanted:
                continue
            wanted.add(name)
            stack.extend(models[name].depends)

    ordered: list[str] = []
    state: dict[str, str] = {}

    def visit(name: str) -> None:
        mark = state.get(name)
        if mark == "done":
            return
        if mark == "visiting":
            raise ModelError(f"dependency cycle through {name}")
        state[name] = "visiting"
        for dep in models[name].depends:
            if dep not in models:
                raise ModelError(f"{name} depends on {dep}, which does not exist")
            visit(dep)
        state[name] = "done"
        ordered.append(name)

    for name in sorted(wanted):
        visit(name)
    return ordered


def build(
    con: duckdb.DuckDBPyConnection,
    models_dir: str | pathlib.Path,
    select: set[str] | None = None,
) -> list[str]:
    """Replace the selected tables atomically and return their build order."""
    models = discover(models_dir)
    ordered = order(models, select)
    con.begin()
    try:
        for name in ordered:
            model = models[name]
            try:
                con.execute(f"CREATE OR REPLACE TABLE main.{name} AS {model.sql}")
            except Exception as exc:  # noqa: BLE001 - re-raised with the model's name
                raise ModelError(f"{model.path.name}: {exc}") from exc
    except BaseException:
        con.rollback()
        raise
    con.commit()
    return ordered

"""
Values as store layout 2 holds them on a SQL store (drivine-cypher-spec#161), written and read by the shared module, as
drivine4j's `ValueLayout` and Drivine for TypeScript's write and read them, so the three libraries hold and read a value
alike. host.yaml's write and read steps pin it.

- A value a save writes (`write`): each temporal value its tag (`{"$t": "date", "v": "2024-01-01", "s": …}`), each map
  key that begins with `$` with one more `$`, at any depth, bytes the list of their signed values, and each float as the
  store holds it: on Postgres a whole one with its fraction, on Oracle every one extended JSON's double
  (`{"$numberDouble": "2.5"}`, NaN and the infinities too), which Oracle's statements read `JSON(… EXTENDED)` so it
  stays a binary double, and on SQLite an infinity as `9e999`; NaN and an infinity the store holds as no number are
  refused by name. It is the store's JSON text, spliced into the statement's own as it is
  (see `Held`, and sql_json.to_json), so a float's text is never read back and written again otherwise. On SQLite a
  value that holds a moment in a time zone by name raises the store's write floor before it is saved
  (`Held.raises_floor`, drivine-cypher-spec#255); Postgres and Oracle hold none yet, and refuse it by name.
- A column a row gives (`read`): each tag read as its text, a TagText that knows the tag's kind, and each escaped key
  unescaped, at any depth.

The module is asked only of a value or a column it has something to decide of: a save's value that holds nothing but
whole numbers, texts, booleans and nulls under keys that don't begin with `$` is written as it is (a TagText, a text a
row gave, is written as the tag it was read from), and a column whose text holds neither `"$` nor `\\u0024` is read as
it is. The module's ValueLayoutTest pins that every tag and escaped key it writes holds `"$`.
"""

from __future__ import annotations

import json
import math
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import date, time, timedelta
from decimal import Decimal
from enum import Enum
from typing import Any, Literal, cast

from pydantic_core import to_jsonable_python

from drivine.drivine_error import DrivineError

SqlStore = Literal["postgres", "oracle", "sqlite"]


@dataclass(frozen=True)
class Held:
    """A value as the store's JSON text, spliced into a statement's JSON as it is (see sql_json.to_json)."""

    text: str
    raises_floor: bool = field(default=False, compare=False)
    """
    Whether the value holds a moment in a time zone by name, which an earlier Drivine would write back with its zone
    lost: on SQLite the store's write floor is raised before a statement writes it (see `raises_floor`).
    """


def store_of(graph: Any) -> SqlStore:
    """The store a graph of a SQL backend is kept on, as the module names it."""
    from drivine.backend.oracle.oracle_graph import OracleGraph
    from drivine.backend.sqlite.sqlite_graph import SqliteGraph

    if isinstance(graph, SqliteGraph):
        return "sqlite"
    return "oracle" if isinstance(graph, OracleGraph) else "postgres"


def held_key(name: str) -> str:
    """A property's name as the store layout holds it: one more `$` before a name that begins with one."""
    return f"${name}" if name.startswith("$") else name


def user_key(held: str) -> str:
    """
    The user's name of a property the store holds as `held`, undoing held_key: `$mail` for `$$mail`. A name held with a
    `$` begins with `$$`; one that begins with a single `$` is no held name, and is given back as it is. The lowercased
    copy of a property is named for the user's name (lower_copies.of), as each lookup and the ignore-case index read it
    (liberation-data/drivine-cypher-spec#355).
    """
    return held[1:] if held.startswith("$$") else held


def write(value: Any, store: SqlStore) -> Any:
    """`value` as a save writes it on `store` (see the module): as it is, or the module's text of it, `Held`."""
    made = prepared(value)
    if _plain(made):
        return made
    from drivine.cypher.shared_compiler import module_text, written

    given = module_text({"write": written(made), "store": store}, store)
    answer = _written_answer(given)
    if answer is None:
        error = json.loads(given).get("error", given)
        raise DrivineError(f"A value can't be written in the store layout: {error}")
    text, floor = answer
    return Held(text, raises_floor=floor)


_FLOOR_KEY = ',"raisesFloor":'
"""What follows the value in the module's answer of one that raises a SQLite store's write floor (#255)."""


def _written_answer(given: str) -> tuple[str, bool] | None:
    """
    The value's text in the module's `{"value": …}` answer to a `write`, spliced out as it is, so a float's text is
    never read and written again, and whether the answer says it raises the store's write floor (`"raisesFloor": 1`,
    after the value, drivine-cypher-spec#255); None where it is no such answer. The value is cut where that key
    begins, never one character before the answer's end, which would keep the key inside the value's text. No JSON
    value's own text ends with `,"raisesFloor":<digits>`, as an object that holds the key closes after it.
    """
    opening = '{"value":'
    if not given.startswith(opening) or not given.endswith("}"):
        return None
    body = given[len(opening) : -1]
    at = body.rfind(_FLOOR_KEY)
    if at >= 0 and body[at + len(_FLOOR_KEY) :].isdigit():
        return body[:at], int(body[at + len(_FLOOR_KEY) :]) > 0
    return body, False


def raises_floor(value: Any) -> bool:
    """
    Whether `value`, a statement's parameters, holds a value a save wrote (`Held`) that raises a SQLite store's write
    floor, at any depth of its maps and lists: the connection raises the floor before it runs such a statement.
    """
    if isinstance(value, Held):
        return value.raises_floor
    if isinstance(value, Mapping):
        return any(raises_floor(it) for it in cast(Mapping[Any, Any], value).values())
    if isinstance(value, (list, tuple)):
        return any(raises_floor(it) for it in cast(Any, value))
    return False


def write_props(props: Mapping[str, Any], store: SqlStore) -> dict[str, Any]:
    """The properties a save writes, each by its name as the layout holds it, and each value as `write` writes it."""
    return {held_key(name): write(value, store) for name, value in props.items()}


def prepared(value: Any) -> Any:
    """
    `value` with what the module isn't given as it is made plain, as a save has written it: an Enum its value, a list,
    tuple, set or iterator the list of its items, a map's keys texts, and any other object (a UUID, a model) its JSON
    as pydantic writes it. The kinds the module writes otherwise are kept: floats, Decimals, temporal values and bytes.
    """
    if value is None or isinstance(value, (bool, int, float, str, Decimal, date, time, timedelta)):
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(cast(Any, value))
    if isinstance(value, Enum):
        return prepared(value.value)
    if isinstance(value, Mapping):
        return {str(key): prepared(it) for key, it in cast(Mapping[Any, Any], value).items()}
    if isinstance(value, (list, tuple, set, frozenset, Iterator)):
        return [prepared(it) for it in cast(Any, value)]
    return prepared(to_jsonable_python(value))


def _plain(value: Any) -> bool:
    """
    Whether the layout holds `value` as plain JSON writes it: only whole numbers, texts, booleans and nulls. A temporal
    value's text a row gave (TagText) is held as the tag it was read from.
    """
    if isinstance(value, TagText):
        return False
    if value is None or isinstance(value, (bool, int, str)):
        return True
    if isinstance(value, Decimal):
        return value.is_finite() and value == value.to_integral_value()
    if isinstance(value, Mapping):
        entries = cast(Mapping[str, Any], value)
        return all(not key.startswith("$") and _plain(it) for key, it in entries.items())
    if isinstance(value, list):
        return all(_plain(it) for it in cast(list[Any], value))
    # A float, a temporal value or bytes: each store holds it its own way.
    return False


def read(text: str, parse: Callable[[str], Any] = json.loads) -> Any:
    """
    A column's JSON text read in the store layout: as `parse` reads it, then, where it holds anything of the layout,
    by the module, so a number `parse` reads its own way (a whole number past a long's range a float) is read alike
    whether or not the column holds a tag or an escaped key.
    """
    if '"$' not in text and "\\u0024" not in text:
        return parse(text)
    return _read_by_module(text) if parse is json.loads else _read_through(parse(text))


def read_value(value: Any) -> Any:
    """
    A column a driver hands over parsed already (Oracle's JSON type, which python-oracledb reads as a dict or a list),
    read in the store layout as `read` reads its text: through the module where a map in it, at any depth, has a key
    that begins with `$`, a tag's or an escaped key's, and as it is otherwise. Drivine for TypeScript's `readLayoutOf`.
    """
    return _read_through(value) if _keyed_with_dollar(value) else value


def _keyed_with_dollar(value: Any) -> bool:
    if isinstance(value, Mapping):
        entries = cast(Mapping[Any, Any], value)
        return any(str(key).startswith("$") or _keyed_with_dollar(it) for key, it in entries.items())
    if isinstance(value, (list, tuple)):
        return any(_keyed_with_dollar(it) for it in cast(Any, value))
    return False


def read_after(text: str, raw: Callable[[Any], Any], parse: Callable[[str], Any] = json.loads) -> Any:
    """
    A column read in the store layout, where the store writes some values its own way in the column's JSON (SQLite's
    NaN, `{"$numberDouble": "NaN"}`): `raw` reads those on the column as `parse` read it, where such a map's key has one
    `$` and a map of the user's with that key has two, as the layout escapes it; the module then reads the rest. Read
    the other way round, the module's unescaping would hand `raw` a user's map as the store's own.
    """
    value = raw(parse(text))
    if '"$' not in text and "\\u0024" not in text:
        return value
    return _read_through(value)


_FLOAT = "\u0000drivine:float:"
"""What a float JSON would misread stands for while it crosses to the module and back: NaN, an infinity, -0.0."""

_TEXT = "\u0000drivine:text:"
"""What a text that begins as a stand-in does crosses with before it, so it comes back the text it was."""


def _read_through(value: Any) -> Any:
    """`value`, read already, read in the store layout by the module, each float JSON would misread kept as it is."""
    return _unmarked(_read_by_module(json.dumps(_marked(value), ensure_ascii=False, separators=(",", ":"))))


def _marked(value: Any) -> Any:
    if isinstance(value, float) and (
        math.isnan(value) or math.isinf(value) or (not value and math.copysign(1, value) < 0)
    ):
        return f"{_FLOAT}{value!r}"
    if isinstance(value, str) and (value.startswith(_FLOAT) or value.startswith(_TEXT)):
        return f"{_TEXT}{value}"
    if isinstance(value, Mapping):
        return {key: _marked(it) for key, it in cast(Mapping[str, Any], value).items()}
    if isinstance(value, list):
        return [_marked(it) for it in cast(list[Any], value)]
    return value


def _unmarked(value: Any) -> Any:
    if isinstance(value, str):
        if value.startswith(_FLOAT):
            return float(value[len(_FLOAT) :])
        return value[len(_TEXT) :] if value.startswith(_TEXT) else value
    if isinstance(value, Mapping):
        return {key: _unmarked(it) for key, it in cast(Mapping[str, Any], value).items()}
    if isinstance(value, list):
        return [_unmarked(it) for it in cast(list[Any], value)]
    return value


class TagText(str):
    """
    A temporal value's text as a row gives it, which knows the kind of the tag it was read from (`kind`: `date`,
    `datetime`, `localdatetime`, `time`, `localtime` or `duration`, as the module names it). It is the text in every
    other way, and a model that validates the field holds a plain `str` of it. The load reads `kind` to refuse a node
    whose NodeId is held as a temporal value by a model that declares the id a `str` or a number, which a lookup by
    the text would never find (liberation-data/drivine#813, drivine-python#560): see GraphObjectMapper. A save, and a
    statement it is bound to, write it as the tag it was read from, so a field declared `Any` saved back keeps its value
    as the store held it, and a lookup by it finds the node (drivine-python#561); text made from it is a plain `str`.
    """

    kind: str

    def __new__(cls, text: str, kind: str) -> TagText:
        made = super().__new__(cls, text)
        made.kind = kind
        return made

    def __getnewargs__(self) -> tuple[str, str]:  # pyright: ignore[reportIncompatibleMethodOverride]
        # A copy or a pickle makes it again with its kind: str's own gives only the text, which __new__ refuses.
        return str(self), self.kind


def _read_by_module(text: str) -> Any:
    from drivine.cypher.shared_compiler import module_text

    given = json.loads(module_text({"read": text, "typed": True}, "sqlite"))
    if "error" in given:
        raise DrivineError(f"A row's value can't be read in the store layout: {given['error']}")
    return _untagged(given["value"])


def _untagged(value: Any) -> Any:
    """
    A value the module read typed, each tag `{"$t": kind, "v": text}` read as its text (TagText), and each map of the
    user's that has a `$t` key of its own, which the module answers as `{"$t": "map", "v": map}`, as that map.
    """
    if isinstance(value, dict):
        entries = cast(dict[str, Any], value)
        kind = entries.get("$t")
        if kind == "map":
            return {key: _untagged(it) for key, it in cast(dict[str, Any], entries["v"]).items()}
        if isinstance(kind, str) and len(entries) == 2 and "v" in entries:
            return TagText(entries["v"], kind)
        return {key: _untagged(it) for key, it in entries.items()}
    if isinstance(value, list):
        return [_untagged(it) for it in cast(list[Any], value)]
    return value

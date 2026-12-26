"""Axon's grid functions: meta, columns, rows and joins.

A port of Haxall 4.0.6's AxonFuncs (meta, cols, col, name, setMeta,
addMeta, join, joinAll, addCol, renameCol(s), reorderCols, setColMeta,
addColMeta, removeCol(s), keepCols, addRow(s), rowToList) and the
haystack Grid.fan/GridBuilder.fan methods they call.  Copyright (c) SkyFoundry
LLC, Brian Frank; Academic Free License 3.0 (see ../HAXALL_LICENSE).

Streams (MStream) as the grid argument are not reproduced: they raise
rt.Unsupported.
"""

from __future__ import annotations

from baler.axon import rt
from baler.axon.lib import axfn
from baler.axon.lib.core import (
    Stream,
    _dict_merge,
    _grid_iter,
    arg_err,
    isTagName,
    need,
    typed,
)
from baler.axon.rt import EMPTY, ArgErr, Col, Dict, Grid, Unsupported, call, type_name


def _build(meta: Dict, cols: list[tuple[str, Dict]], rows: list[list]) -> Grid:
    """GridBuilder: tag-name columns, no duplicates, one cell per column."""
    seen = set()
    for name, _ in cols:
        if not isTagName(name):
            raise ArgErr(f"Invalid col name: {name} (must be valid tag name, see Etc.toTagName)")
    for name, _ in cols:
        if name in seen:
            raise rt.Err(f"Duplicate col name: {name}")
        seen.add(name)
    out_cols = [Col(n, m) for n, m in cols]
    out_rows = []
    for cells in rows:
        out_rows.append(Dict({n: v for (n, _), v in zip(cols, cells) if v is not None}))
    return Grid(out_cols, out_rows, meta)


def _grid(g, fn: str) -> Grid:
    if isinstance(g, Grid):
        return g
    if isinstance(g, Stream):
        raise Unsupported(f"{fn} on a stream")
    raise arg_err(fn, g)


def _make_dict(m) -> Dict:
    if m is None:
        return EMPTY
    return typed(m, Dict, "Dict")


def _to_col(g: Grid, c, checked: bool = True) -> Col | None:
    if isinstance(c, str):
        name = c
    elif isinstance(c, Col):
        name = c.name
    else:
        raise ArgErr(f"Expected Col or Str col name, not '{type_name(c)}'")
    col = g.col(name)
    if col is None and checked:
        raise rt.UnknownNameErr(name)
    return col


def _cells(g: Grid, cols: list[Col]) -> list[list]:
    return [[r.get(c.name) for c in cols] for r in g.rows]


@axfn()
def meta(val):
    if isinstance(val, Grid):
        return val.meta
    if isinstance(val, Col):
        return val.meta
    raise arg_err("meta", val)


@axfn()
def cols(grid):
    return list(typed(grid, Grid, "Grid").cols)


@axfn()
def col(grid, name, checked=True):
    return _to_col(typed(grid, Grid, "Grid"), typed(name, str, "Str"), rt.truth(checked))


@axfn()
def name(val):
    if isinstance(val, Col):
        return val.name
    raise arg_err("name", val)


@axfn()
def setMeta(grid, meta_):
    g = _grid(grid, "setMeta")
    return _build(_make_dict(meta_), [(c.name, c.meta) for c in g.cols], _cells(g, g.cols))


@axfn()
def addMeta(grid, meta_):
    g = _grid(grid, "setMeta")
    return _build(_dict_merge(g.meta, _make_dict(meta_)), [(c.name, c.meta) for c in g.cols], _cells(g, g.cols))


def _key_index(keys: list, k) -> int:
    for i, x in enumerate(keys):
        if rt.equals(x, k):
            return i
    return -1


def _join(a: Grid, b: Grid, join_col) -> Grid:
    ac, bc = _to_col(a, join_col), _to_col(b, join_col)
    cols = []
    for c in a.cols:
        cols.append((c.name, _dict_merge(c.meta, bc.meta) if c is ac else c.meta))
    for c in b.cols:
        if c is bc:
            continue
        if a.col(c.name) is not None:
            raise rt.Err(f"Join column name conflict {c.name}")
        cols.append((c.name, c.meta))
    keys, brows = [], []
    for r in b.rows:
        k = r.get(bc.name)
        if k is None:
            raise Unsupported("a join key that is null (a null Map key in Fantom)")
        if _key_index(keys, k) >= 0:
            raise ArgErr(f"Key already mapped: {rt.to_str(k)}")
        keys.append(k)
        brows.append(r)
    rows = []
    for r in a.rows:
        cells = [r.get(c.name) for c in a.cols]
        k = r.get(ac.name)
        if k is None:
            raise Unsupported("a join key that is null (a null Map key in Fantom)")
        i = _key_index(keys, k)
        brow = None
        if i >= 0:
            brow = brows.pop(i)
            keys.pop(i)
        for c in b.cols:
            if c is bc:
                continue
            cells.append(None if brow is None else brow.get(c.name))
        rows.append(cells)
    for r in brows:
        cells = [r.get(bc.name) if c is ac else None for c in a.cols]
        cells += [r.get(c.name) for c in b.cols if c is not bc]
        rows.append(cells)
    return _build(_dict_merge(a.meta, b.meta), cols, rows)


@axfn()
def join(a, b, joinColName):
    return _join(typed(a, Grid, "Grid"), typed(b, Grid, "Grid"), typed(joinColName, str, "Str"))


@axfn()
def joinAll(grids, joinColName):
    gs = typed(grids, list, "List")
    if not gs:
        raise ArgErr("Grid.joinAll no grids specified")
    res = need(gs[0], Grid, "Grid")
    for g in gs[1:]:
        res = _join(res, need(g, Grid, "Grid"), typed(joinColName, str, "Str"))
    return res


@axfn()
def addCol(grid, col_, fn):
    g = typed(grid, Grid, "Grid")
    m = EMPTY
    if isinstance(col_, Dict):
        m = col_
        nm = col_.get("name")
        if nm is None:
            raise rt.UnknownNameErr("name")
        nm = need(nm, str, "Str")
    elif isinstance(col_, str):
        nm = col_
    else:
        raise rt.NullErr("Coerce to non-null")  # (col as Dict)->name
    cols = [(c.name, c.meta) for c in g.cols] + [(nm, m)]
    rows = []
    for r, i in _grid_iter(g):
        rows.append([r.get(c.name) for c in g.cols] + [call(fn, r, i)])
    return _build(g.meta, cols, rows)


@axfn()
def renameCol(grid, oldName, newName):
    g = typed(grid, Grid, "Grid")
    x = _to_col(g, typed(oldName, str, "Str"))
    new = typed(newName, str, "Str")
    return _build(g.meta, [(new if c is x else c.name, c.meta) for c in g.cols], _cells(g, g.cols))


@axfn()
def renameCols(grid, mapping):
    g = typed(grid, Grid, "Grid")
    m = EMPTY if mapping is None else typed(mapping, Dict, "Dict")  # Etc.dictToMap(null) is empty
    if m.is_empty():
        return g
    names = {}
    for old, new in m.items():
        c = _to_col(g, old, False)
        if c is not None:
            names[c.name] = need(new, str, "Str")
    return _build(g.meta, [(names.get(c.name, c.name), c.meta) for c in g.cols], _cells(g, g.cols))


@axfn()
def reorderCols(grid, colNames):
    g = _grid(grid, "reorderCols")
    order = []
    for n in typed(colNames, list, "List"):
        c = _to_col(g, n, False)
        if c is not None:
            order.append(c)
    return _build(g.meta, [(c.name, c.meta) for c in order], _cells(g, order))


@axfn()
def setColMeta(grid, name_, meta_):
    g = _grid(grid, "setColMeta")
    c = _to_col(g, typed(name_, str, "Str"), False)
    if c is None:
        return g
    m = _make_dict(meta_)
    return _build(g.meta, [(x.name, m if x is c else x.meta) for x in g.cols], _cells(g, g.cols))


@axfn()
def addColMeta(grid, name_, meta_):
    g = _grid(grid, "addColMeta")
    c = _to_col(g, typed(name_, str, "Str"), False)
    if c is None:
        return g
    m = _dict_merge(c.meta, _make_dict(meta_))
    return _build(g.meta, [(x.name, m if x is c else x.meta) for x in g.cols], _cells(g, g.cols))


def _remove(g: Grid, to_remove: list) -> Grid:
    if not to_remove:
        return g
    names = set()
    for x in to_remove:
        c = _to_col(g, x, False)
        if c is not None:
            names.add(c.name)
    if not names:
        return g
    keep = [c for c in g.cols if c.name not in names]
    return _build(g.meta, [(c.name, c.meta) for c in keep], _cells(g, keep))


@axfn()
def removeCol(grid, col_):
    g = _grid(grid, "removeCol")
    c = _to_col(g, col_, False)
    if c is None:
        return g
    keep = [x for x in g.cols if x is not c]
    return _build(g.meta, [(x.name, x.meta) for x in keep], _cells(g, keep))


@axfn()
def removeCols(grid, cols_):
    return _remove(_grid(grid, "removeCols"), typed(cols_, list, "List"))


@axfn()
def keepCols(grid, cols_):
    g = _grid(grid, "keepCols")
    keep = set()
    for x in typed(cols_, list, "List"):
        c = _to_col(g, x, False)
        if c is not None:
            keep.add(c.name)
    return _remove(g, [c for c in g.cols if c.name not in keep])


@axfn()
def addRow(grid, newRow):
    if newRow is None:
        raise rt.NullErr("Coerce to non-null")
    return addRows(grid, [typed(newRow, Dict, "Dict")])


@axfn()
def addRows(grid, newRows):
    g = typed(grid, Grid, "Grid")
    if isinstance(newRows, list):
        new = newRows
    elif isinstance(newRows, Grid):
        new = list(newRows.rows)
    elif newRows is None:
        raise Unsupported("addRows of null")
    else:
        raise ArgErr(f"Invalid newRows type: {type_name(newRows)}")
    if not new:
        return g
    rows = list(g.rows)
    for r in new:
        if not isinstance(r, Dict):
            raise Unsupported(f"addRows of a list holding a {type_name(r)} (Haxall: ArrayStoreException)")
        rows.append(r)
    cols: dict[str, Dict] = {c.name: c.meta for c in g.cols}
    for r in rows:
        for k, _ in r.items():
            if k not in cols:
                cols[k] = EMPTY
    if len(cols) > 1 and "empty" in cols and all(not r.has("empty") for r in rows):
        del cols["empty"]
    names = list(cols)
    return _build(g.meta, [(n, cols[n]) for n in names], [[r.get(n) for n in names] for r in rows])


@axfn()
def rowToList(row):
    raise Unsupported("rowToList (a Row's grid is not tracked)")

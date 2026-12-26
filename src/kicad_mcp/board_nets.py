"""Nets in board files: numbered up to KiCad 9, named from KiCad 10 on.

KiCad 8 lists a board's nets, as (net 3 "GND"), and tracks refer to them by
number: (net 3). KiCad 10 has no list and writes (net "GND") everywhere. All
other modules work with numbers, so nets are numbered when a board is read
and get their names back when it is written.
"""

from __future__ import annotations

from .sexp_parser import QuotedString, SexpList

_ALWAYS_HAVE_A_NET = ("segment", "arc", "via", "zone")
# KiCad writes the net list after these
_HEADER = ("version", "generator", "generator_version", "general", "paper", "page", "title_block",
           "layers", "setup", "property")


def _named(net: SexpList | None) -> bool:
    return net is not None and len(net.children) == 2 and isinstance(net.children[1], QuotedString)


def _holders(root: SexpList) -> list[SexpList]:
    """Everything on a board that can have a net."""
    items = [c for c in root.children if isinstance(c, SexpList) and c.tag != "net"]
    return items + [c for fp in items if fp.tag == "footprint"
                    for c in fp.children if isinstance(c, SexpList)]


def number_nets(root: SexpList) -> None:
    """Give a board that refers to nets by name a net list and numbers, in place."""
    holders = _holders(root)
    if not any(_named(h.find("net")) for h in holders):
        return
    numbers = {"": 0}
    for holder in holders:
        net = holder.find("net")
        if net is None:
            if holder.tag in _ALWAYS_HAVE_A_NET:
                holder.append(SexpList(["net", 0]))
            continue
        name = net.children[1]
        number = numbers.setdefault(str(name), len(numbers))
        net.children = ["net", number, name] if holder.tag == "pad" else ["net", number]
        if holder.tag == "zone":
            holder.children.insert(_index(holder, net) + 1, SexpList(["net_name", name]))
    start = next((i for i, c in enumerate(root.children)
                  if isinstance(c, SexpList) and c.tag not in _HEADER), len(root.children))
    root.children[start:start] = [
        SexpList(["net", number, QuotedString(name)]) for name, number in numbers.items()]
    root.nets_by_name = True


def name_nets(root: SexpList) -> SexpList:
    """A copy of a numbered board as KiCad 10 writes it. Shares the parts that don't change."""
    names = {int(n.children[1]): QuotedString(n.children[2]) for n in root.find_all("net")}

    def renamed(holder: SexpList) -> SexpList:
        net = holder.find("net")
        if net is None:
            return holder
        name = names.get(int(net.children[1]), QuotedString(""))
        children = []
        for child in holder.children:
            if child is net:
                if name:
                    children.append(SexpList(["net", name]))
            elif not (isinstance(child, SexpList) and child.tag == "net_name"):
                children.append(child)
        return SexpList(children)

    def converted(item: object) -> object:
        if not isinstance(item, SexpList):
            return item
        if item.tag == "footprint":
            return SexpList([renamed(c) if isinstance(c, SexpList) else c for c in item.children])
        return renamed(item)

    return SexpList([converted(c) for c in root.children
                     if not (isinstance(c, SexpList) and c.tag == "net")])


def _index(parent: SexpList, child: SexpList) -> int:
    return next(i for i, c in enumerate(parent.children) if c is child)

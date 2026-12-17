"""The patch model shared by every output format.

A feature (Classic Controller, GameCube controller) is a list of operations
against one region's main.dol.  The same list is turned into:
  * a patched main.dol            (static: trampolines live in injected sections)
  * a Gecko code list             (Hook -> C2, Patch -> 04/06, Blob -> 06)
  * a Riivolution <patch> element (everything as <memory> writes)
so the three can never drift apart.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field

from layout import CAVE_BASE, CAVE_LIMIT


def b_insn(target, frm, link=False):
    off = target - frm
    if not -0x2000000 <= off < 0x2000000 or off & 3:
        raise ValueError("branch 0x%08X -> 0x%08X out of range" % (frm, target))
    return 0x48000000 | (off & 0x03FFFFFC) | (1 if link else 0)


@dataclass
class Patch:
    """Overwrite bytes in place; `orig` is what retail has there."""

    addr: int
    new: bytes
    orig: bytes
    note: str = ""


@dataclass
class Hook:
    """Replace the instruction at `site` with a branch to a trampoline.

    payload[:-1] is the trampoline body (it must itself execute the displaced
    instruction `orig`); payload[-1] is a placeholder that becomes the branch
    back to site+4.  `tramp` is where the static build puts it.
    """

    site: int
    orig: int
    payload: list
    tramp: int
    note: str = ""


@dataclass
class Blob:
    """New code/data in the injected section."""

    addr: int
    data: bytes
    note: str = ""


@dataclass
class Feature:
    name: str
    title: str
    region: str
    ops: list = field(default_factory=list)

    # ------------------------------------------------------------ static view
    def writes(self):
        """(addr, bytes) for a permanent main.dol patch."""
        out = []
        for op in self.ops:
            if isinstance(op, Patch):
                out.append((op.addr, op.new))
            elif isinstance(op, Blob):
                out.append((op.addr, op.data))
            elif isinstance(op, Hook):
                body = list(op.payload[:-1]) + [b_insn(op.site + 4, op.tramp + 4 * (len(op.payload) - 1))]
                out.append((op.tramp, b"".join(struct.pack(">I", w) for w in body)))
                out.append((op.site, struct.pack(">I", b_insn(op.tramp, op.site))))
        return out

    def check_pristine(self, dol):
        """Names of ops whose retail bytes do not match (empty = good to patch)."""
        bad = []
        for op in self.ops:
            if isinstance(op, Patch):
                if dol.read(op.addr, len(op.orig)) != op.orig:
                    bad.append("0x%08X" % op.addr)
            elif isinstance(op, Hook):
                if dol.read(op.site, 4) != struct.pack(">I", op.orig):
                    bad.append("0x%08X" % op.site)
        return bad

    def is_applied(self, dol):
        """True when every site already carries this feature's bytes."""
        for addr, data in self.writes():
            if addr < 0x80004000:
                cur = dol.read(addr, len(data))
                if cur is not None and cur != data:
                    return False
                if cur is None:
                    return False
            elif dol.read(addr, len(data)) != data:
                return False
        return True

    # ------------------------------------------------------------- Gecko view
    def gecko_lines(self):
        out = []
        for op in self.ops:
            if isinstance(op, Patch):
                if op.note:
                    out.append("* " + op.note)
                if len(op.new) == 4:
                    out.append("04%06X %08X" % (op.addr & 0x01FFFFFF, struct.unpack(">I", op.new)[0]))
                else:
                    out += _gecko_bytes(op.addr, op.new)
            elif isinstance(op, Blob):
                if op.note:
                    out.append("* " + op.note)
                out += _gecko_bytes(op.addr, op.data)
            elif isinstance(op, Hook):
                words = list(op.payload)
                if len(words) % 2:
                    words.insert(len(words) - 1, 0x60000000)
                if op.note:
                    out.append("* " + op.note)
                out.append("C2%06X %08X" % (op.site & 0x01FFFFFF, len(words) // 2))
                for i in range(0, len(words), 2):
                    out.append("%08X %08X" % (words[i], words[i + 1]))
        return out

    # ------------------------------------------------------- Riivolution view
    def memory_elements(self):
        out = []
        for addr, data in sorted(self.writes()):
            out.append('<memory offset="0x%08X" value="%s" />' % (addr, data.hex().upper()))
        return out


def _gecko_bytes(addr, data):
    """06 code: raw byte run, padded to a multiple of 8 bytes in the line data."""
    out = ["06%06X %08X" % (addr & 0x01FFFFFF, len(data))]
    padded = data + b"\0" * (-len(data) % 8)
    for i in range(0, len(padded), 8):
        out.append("%s %s" % (padded[i : i + 4].hex().upper(), padded[i + 4 : i + 8].hex().upper()))
    return out


SECTION_RANGES = [
    (0x800009A0, 0x80000BD0),
    (0x800014A0, 0x80001600),
    (0x80001820, 0x80002400),
    (0x80002780, 0x800029C0),
]


def apply_static(dol, features):
    """Write every feature into `dol` (a dol.Dol), adding injected section(s).

    Raises if a site does not hold retail bytes. Returns bytes added in new sections.
    """
    for f in features:
        bad = f.check_pristine(dol)
        if bad:
            raise ValueError(
                "%s: unexpected bytes at %s (already patched, or not this game build)" % (f.title, ", ".join(bad))
            )
    writes = []
    for f in features:
        writes += f.writes()

    cave = [(a, d) for a, d in writes if a < 0x80004000]
    rest = [(a, d) for a, d in writes if a >= 0x80004000]

    added_bytes = 0
    if cave:
        for start, limit in SECTION_RANGES:
            in_range = [(a, d) for a, d in cave if start <= a < limit]
            if not in_range:
                continue
            end = max(a + len(d) for a, d in in_range)
            size = (end - start + 0x1F) & ~0x1F
            existing = next((s for s in dol.secs if s[1] == start and s[3] < 7), None)
            buf = bytearray(max(size, existing[2] if existing else 0))
            if existing:
                buf[: existing[2]] = dol.read(start, existing[2])
            for a, d in in_range:
                rel = a - start
                buf[rel : rel + len(d)] = d
            padded = bytes(buf)
            pad_rem = (-len(padded)) % 0x20
            padded += b"\0" * pad_rem
            if existing:
                dol.replace_text_section(start, padded)
            else:
                dol.add_text_section(start, padded)
            added_bytes += len(padded)

    for a, d in rest:
        dol.write(a, d)

    return added_bytes

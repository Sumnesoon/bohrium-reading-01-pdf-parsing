"""minipdf -- a self-contained, pure-Python-stdlib PDF reader.

This module is the zero-dependency fallback backend of the ``docparse`` skill.
It imports only the Python standard library and never touches the network.

Public API (stable -- the main parser calls exactly this)::

    probe() -> dict
    open_pdf(path) -> Document
    quick_text(path) -> list[str]

    Document.page_count : int
    Document.encrypted  : bool
    Document.needs_pass : bool
    Document.metadata   : dict
    Document.warnings   : list[str]
    Document.page(i) -> Page
    Document.close()

    Page.width/height/rotation, text_layer_chars, runs, drawings, images
    Page.extract_text() -> str
    Page.warnings

Coordinate model
----------------
All geometry exposed by :class:`Page` uses a *top-left* origin in PDF points
(the rotated / displayed page frame), with ``y0 < y1`` for runs and for
rectangle/curve drawings.  ``seq`` is a per-page paint-order counter shared by
runs, drawings and images.  ``text_layer_chars`` counts non-whitespace
characters of the reconstructed text layer.

``run["mapped"]`` is ``False`` whenever any glyph in the run reached Unicode
through a fallback guess instead of ``/ToUnicode`` or a declared encoding, so
the caller can downgrade confidence for those runs.
"""

from __future__ import annotations
import sys as _sys
_sys.dont_write_bytecode = True

import binascii
import math
import re
import struct
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

__version__ = "minipdf 1.0"

__all__ = ["MinipdfError", "probe", "open_pdf", "quick_text", "Document", "Page"]


class MinipdfError(Exception):
    """Raised only when a file cannot be opened at all."""


# --------------------------------------------------------------------------
# low level PDF object model
# --------------------------------------------------------------------------

class Name(str):
    """A PDF name object (``/Foo``).  Subclasses ``str`` for cheap hashing."""

    __slots__ = ()

    def __repr__(self) -> str:  # pragma: no cover - debugging helper
        return "/" + str.__str__(self)


class Keyword:
    """A bare keyword token (operator names in content streams)."""

    __slots__ = ("value",)

    def __init__(self, value: bytes) -> None:
        self.value = value

    def __repr__(self) -> str:  # pragma: no cover - debugging helper
        return "Keyword(%r)" % (self.value,)


@dataclass(frozen=True)
class Ref:
    """An indirect reference (``12 0 R``)."""

    num: int
    gen: int = 0

    def __repr__(self) -> str:  # pragma: no cover - debugging helper
        return "%d %d R" % (self.num, self.gen)


class Stream:
    """A stream object: a dictionary plus raw (still encoded) bytes."""

    __slots__ = ("d", "raw", "doc", "num", "gen", "_data", "failed")

    def __init__(self, d: dict, raw: bytes, doc: "Document" = None,
                 num: int = 0, gen: int = 0) -> None:
        self.d = d
        self.raw = raw
        self.doc = doc
        self.num = num
        self.gen = gen
        self._data = None
        self.failed = False

    def data(self) -> bytes:
        """Decoded stream payload (``b""`` when the codec is unsupported)."""
        if self._data is None:
            raw = self.raw
            cry = getattr(self.doc, "_crypt", None)
            if cry is not None and cry.ok:
                try:
                    raw = cry.decrypt_stream(raw, self.num, self.gen)
                except Exception:
                    pass
            out = decode_stream(self.d, raw)
            if out is None:
                self.failed = True
                out = b""
            self._data = out
        return self._data

    def get(self, key: str, default: Any = None) -> Any:
        return self.d.get(key, default)

    def __repr__(self) -> str:  # pragma: no cover - debugging helper
        return "<Stream %d %d %r>" % (self.num, self.gen, self.d)


_WS = b"\x00\x09\x0a\x0c\x0d\x20"
_DELIM = b"()<>[]{}/%"
_WS_RUN = re.compile(rb"[\x00\t\n\x0c\r ]+")
_BARE_RUN = re.compile(rb"[^\x00\t\n\x0c\r ()<>\[\]{}/%]+")


class Lexer:
    """Tokenizer / recursive descent parser over a bytes buffer.

    ``refs=False`` skips the ``n g R`` look-ahead; content streams never
    contain indirect references, so this roughly halves their token cost.
    """

    __slots__ = ("buf", "pos", "end", "refs")

    def __init__(self, buf: bytes, pos: int = 0, refs: bool = True) -> None:
        self.buf = buf
        self.pos = pos
        self.end = len(buf)
        self.refs = refs

    # -- primitives -------------------------------------------------------
    def skip_ws(self) -> None:
        buf = self.buf
        m = _WS_RUN.match(buf, self.pos)
        if m is not None:
            self.pos = m.end()
        if self.pos < self.end and buf[self.pos] == 0x25:  # '%'
            i = self.pos
            n = self.end
            while i < n:
                c = buf[i]
                if c in _WS:
                    i += 1
                elif c == 0x25:
                    while i < n and buf[i] not in b"\r\n":
                        i += 1
                else:
                    break
            self.pos = i

    def at_eof(self) -> bool:
        self.skip_ws()
        return self.pos >= self.end

    def _read_bare(self) -> bytes:
        m = _BARE_RUN.match(self.buf, self.pos)
        if m is None:
            return b""
        self.pos = m.end()
        return m.group()

    def _read_bare_opt(self) -> Optional[bytes]:
        if self.pos >= self.end:
            return None
        c = self.buf[self.pos]
        if c in _WS or c in _DELIM:
            return None
        return self._read_bare()

    # -- object parsing ---------------------------------------------------
    def parse(self) -> Any:
        self.skip_ws()
        if self.pos >= self.end:
            raise MinipdfError("unexpected end of data")
        c = self.buf[self.pos]
        if c == 0x2F:
            return self._parse_name()
        if c == 0x28:
            return self._parse_literal_string()
        if c == 0x3C:
            if self.pos + 1 < self.end and self.buf[self.pos + 1] == 0x3C:
                return self._parse_dict()
            return self._parse_hex_string()
        if c == 0x5B:
            return self._parse_array()
        if c in b"+-.0123456789":
            return self._parse_number_or_ref()
        if c in (0x74, 0x66, 0x6E):
            tok = self._read_bare()
            if tok == b"true":
                return True
            if tok == b"false":
                return False
            if tok == b"null":
                return None
            return Keyword(tok)
        return Keyword(self._read_bare())

    def _parse_name(self) -> Name:
        buf = self.buf
        i = self.pos + 1
        n = self.end
        out = bytearray()
        while i < n:
            c = buf[i]
            if c in _WS or c in _DELIM:
                break
            if c == 0x23 and i + 2 < n:  # '#xx' escape
                try:
                    out.append(int(buf[i + 1:i + 3], 16))
                    i += 3
                    continue
                except ValueError:
                    pass
            out.append(c)
            i += 1
        self.pos = i
        return Name(out.decode("latin-1"))

    def _parse_literal_string(self) -> bytes:
        buf = self.buf
        n = self.end
        i = self.pos + 1
        depth = 1
        out = bytearray()
        while i < n:
            c = buf[i]
            if c == 0x5C:  # backslash
                i += 1
                if i >= n:
                    break
                e = buf[i]
                if e == 0x6E:
                    out.append(0x0A)
                elif e == 0x72:
                    out.append(0x0D)
                elif e == 0x74:
                    out.append(0x09)
                elif e == 0x62:
                    out.append(0x08)
                elif e == 0x66:
                    out.append(0x0C)
                elif e in (0x28, 0x29, 0x5C):
                    out.append(e)
                elif 0x30 <= e <= 0x37:
                    j = i
                    while j < n and j < i + 3 and 0x30 <= buf[j] <= 0x37:
                        j += 1
                    out.append(int(buf[i:j], 8) & 0xFF)
                    i = j - 1
                elif e == 0x0A:
                    pass
                elif e == 0x0D:
                    if i + 1 < n and buf[i + 1] == 0x0A:
                        i += 1
                else:
                    out.append(e)
            elif c == 0x28:
                depth += 1
                out.append(c)
            elif c == 0x29:
                depth -= 1
                if depth == 0:
                    i += 1
                    break
                out.append(c)
            else:
                out.append(c)
            i += 1
        self.pos = i
        return bytes(out)

    def _parse_hex_string(self) -> bytes:
        buf = self.buf
        n = self.end
        i = self.pos + 1
        digits = []
        while i < n:
            c = buf[i]
            if c == 0x3E:
                i += 1
                break
            if c in _WS:
                i += 1
                continue
            digits.append(chr(c))
            i += 1
        self.pos = i
        if len(digits) & 1:
            digits.append("0")
        try:
            return binascii.unhexlify("".join(digits).encode("ascii"))
        except Exception:
            return b""

    def _parse_array(self) -> list:
        out = []
        self.pos += 1
        while True:
            self.skip_ws()
            if self.pos >= self.end:
                break
            c = self.buf[self.pos]
            if c == 0x5D:
                self.pos += 1
                break
            if c == 0x3E and self.pos + 1 < self.end and self.buf[self.pos + 1] == 0x3E:
                break
            try:
                out.append(self.parse())
            except MinipdfError:
                break
        return out

    def _parse_dict(self) -> dict:
        out = {}
        self.pos += 2
        while True:
            self.skip_ws()
            if self.pos >= self.end:
                break
            if self.buf[self.pos:self.pos + 2] == b">>":
                self.pos += 2
                break
            try:
                key = self.parse()
            except MinipdfError:
                break
            if isinstance(key, Keyword) or not isinstance(key, str):
                continue
            try:
                val = self.parse()
            except MinipdfError:
                break
            out[str(key)] = val
        return out

    def _parse_number_or_ref(self) -> Any:
        tok = self._read_bare()
        num = _to_num(tok)
        if self.refs and isinstance(num, int) and num >= 0:
            save = self.pos
            self.skip_ws()
            tok2 = self._read_bare_opt()
            if tok2 is not None and tok2.isdigit():
                self.skip_ws()
                tok3 = self._read_bare_opt()
                if tok3 == b"R":
                    return Ref(num, int(tok2))
            self.pos = save
        return num


def _to_num(tok: bytes) -> Any:
    if not tok:
        return 0
    if b"." in tok or b"e" in tok or b"E" in tok:
        try:
            return float(tok)
        except ValueError:
            return 0.0
    try:
        return int(tok)
    except ValueError:
        try:
            return float(tok)
        except ValueError:
            return 0


# --------------------------------------------------------------------------
# stream filters
# --------------------------------------------------------------------------

def _inflate(data: bytes) -> bytes:
    """zlib/deflate decode that tolerates truncated and corrupt data."""
    if not data:
        return b""
    for wbits in (15, -15):
        try:
            d = zlib.decompressobj(wbits)
            out = d.decompress(data)
            out += d.flush()
            return out
        except zlib.error:
            continue
        except Exception:
            continue
    # last resort: keep whatever we can decompress chunk by chunk
    for wbits in (15, -15):
        try:
            d = zlib.decompressobj(wbits)
            out = b""
            step = 65536
            for i in range(0, len(data), step):
                try:
                    out += d.decompress(data[i:i + step])
                except zlib.error:
                    break
            if out:
                return out
        except Exception:
            continue
    return b""


def _lzw_decode(data: bytes, early: int = 1) -> bytes:
    out = bytearray()
    table = [bytes([i]) for i in range(256)] + [b"", b""]
    nbits = 9
    prev = None
    buf = 0
    bits = 0
    pos = 0
    n = len(data)
    while True:
        while bits < nbits and pos < n:
            buf = (buf << 8) | data[pos]
            pos += 1
            bits += 8
        if bits < nbits:
            break
        code = (buf >> (bits - nbits)) & ((1 << nbits) - 1)
        bits -= nbits
        if code == 256:
            table = [bytes([i]) for i in range(256)] + [b"", b""]
            nbits = 9
            prev = None
            continue
        if code == 257:
            break
        if prev is None:
            if code >= len(table):
                break
            entry = table[code]
        elif code < len(table):
            entry = table[code]
        else:
            entry = prev + prev[:1]
        out += entry
        if prev is not None:
            table.append(prev + entry[:1])
            if len(table) + early >= (1 << nbits) and nbits < 12:
                nbits += 1
        prev = entry
    return bytes(out)


def _a85_decode(data: bytes) -> bytes:
    stripped = bytes(b for b in data if b not in _WS)
    if stripped.startswith(b"<~"):
        stripped = stripped[2:]
    if stripped.endswith(b"~>"):
        stripped = stripped[:-2]
    out = bytearray()
    group = []
    for ch in stripped:
        if ch == 0x7A and not group:
            out += b"\x00\x00\x00\x00"
            continue
        v = ch - 33
        if v < 0 or v > 84:
            continue
        group.append(v)
        if len(group) == 5:
            num = 0
            for g in group:
                num = num * 85 + g
            out += num.to_bytes(4, "big", signed=False)
            group = []
    if group:
        k = len(group)
        group += [84] * (5 - k)
        num = 0
        for g in group:
            num = num * 85 + g
        out += num.to_bytes(4, "big")[:k - 1]
    return bytes(out)


def _ahx_decode(data: bytes) -> bytes:
    data = re.sub(rb"[^0-9A-Fa-f>]", b"", data)
    idx = data.find(b">")
    if idx >= 0:
        data = data[:idx]
    if len(data) & 1:
        data += b"0"
    try:
        return binascii.unhexlify(data)
    except Exception:
        return b""


def _rl_decode(data: bytes) -> bytes:
    out = bytearray()
    i = 0
    n = len(data)
    while i < n:
        l = data[i]
        i += 1
        if l == 128:
            break
        if l < 128:
            out += data[i:i + l + 1]
            i += l + 1
        else:
            if i >= n:
                break
            out += bytes([data[i]]) * (257 - l)
            i += 1
    return bytes(out)


def _apply_predictor(data: bytes, parms: dict) -> bytes:
    try:
        pred = int(parms.get("Predictor", 1))
    except Exception:
        return data
    if pred <= 1:
        return data
    try:
        colors = int(parms.get("Colors", 1))
        bpc = int(parms.get("BitsPerComponent", 8))
        columns = int(parms.get("Columns", 1))
    except Exception:
        return data
    if colors <= 0 or bpc <= 0 or columns <= 0:
        return data
    bpp = max(1, (colors * bpc + 7) // 8)
    rowlen = (columns * colors * bpc + 7) // 8
    if rowlen <= 0:
        return data
    if pred == 2:
        out = bytearray()
        prev = bytearray(rowlen)
        for i in range(0, len(data) - rowlen + 1, rowlen):
            row = bytearray(data[i:i + rowlen])
            for j in range(rowlen - 1, bpp - 1, -1):
                row[j] = (row[j] + row[j - bpp]) & 0xFF
            out += row
        return bytes(out)
    if 10 <= pred <= 15:
        out = bytearray()
        prev = bytearray(rowlen)
        i = 0
        n = len(data)
        while i + 1 + rowlen <= n:
            ft = data[i]
            i += 1
            row = bytearray(data[i:i + rowlen])
            i += rowlen
            if ft == 1:
                for j in range(bpp, rowlen):
                    row[j] = (row[j] + row[j - bpp]) & 0xFF
            elif ft == 2:
                for j in range(rowlen):
                    row[j] = (row[j] + prev[j]) & 0xFF
            elif ft == 3:
                for j in range(rowlen):
                    left = row[j - bpp] if j >= bpp else 0
                    row[j] = (row[j] + ((left + prev[j]) >> 1)) & 0xFF
            elif ft == 4:
                for j in range(rowlen):
                    a = row[j - bpp] if j >= bpp else 0
                    b = prev[j]
                    c = prev[j - bpp] if j >= bpp else 0
                    p = a + b - c
                    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                    if pa <= pb and pa <= pc:
                        pr = a
                    elif pb <= pc:
                        pr = b
                    else:
                        pr = c
                    row[j] = (row[j] + pr) & 0xFF
            out += row
            prev = row
        return bytes(out)
    return data


_IMAGE_CODECS = ("DCTDecode", "DCT", "JPXDecode", "CCITTFaxDecode", "JBIG2Decode")


def decode_stream(d: dict, raw: bytes) -> Optional[bytes]:
    """Apply the filter chain.  ``None`` means the codec is unsupported."""
    filters = d.get("Filter")
    if filters is None:
        return raw
    if isinstance(filters, (str, Name)):
        filters = [filters]
    if not isinstance(filters, list):
        return raw
    parms = d.get("DecodeParms", d.get("DP"))
    if not isinstance(parms, list):
        parms = [parms] * len(filters)
    data = raw
    for i, f in enumerate(filters):
        name = str(f)
        p = parms[i] if i < len(parms) and isinstance(parms[i], dict) else None
        if name in ("FlateDecode", "Fl"):
            data = _inflate(data)
            if p:
                data = _apply_predictor(data, p)
        elif name in ("LZWDecode", "LZW"):
            early = 1
            if p:
                try:
                    early = int(p.get("EarlyChange", 1))
                except Exception:
                    early = 1
            data = _lzw_decode(data, early)
            if p:
                data = _apply_predictor(data, p)
        elif name in ("ASCIIHexDecode", "AHx"):
            data = _ahx_decode(data)
        elif name in ("ASCII85Decode", "A85"):
            data = _a85_decode(data)
        elif name in ("RunLengthDecode", "RL"):
            data = _rl_decode(data)
        elif name == "Crypt":
            if p and str(p.get("Name", "")) == "Identity":
                continue
            continue
        elif name in _IMAGE_CODECS:
            return None
        else:
            return None
    return data


# --------------------------------------------------------------------------
# encryption (standard security handler)
# --------------------------------------------------------------------------

_PAD = bytes([
    0x28, 0xBF, 0x4E, 0x5E, 0x4E, 0x75, 0x8A, 0x41, 0x64, 0x00, 0x4E, 0x56,
    0xFF, 0xFA, 0x01, 0x08, 0x2E, 0x2E, 0x00, 0xB6, 0xD0, 0x68, 0x3E, 0x80,
    0x2F, 0x0C, 0xA9, 0xFE, 0x64, 0x53, 0x69, 0x7A,
])


def _rc4(key: bytes, data: bytes) -> bytes:
    if not key:
        return data
    s = list(range(256))
    j = 0
    klen = len(key)
    for i in range(256):
        j = (j + s[i] + key[i % klen]) & 0xFF
        s[i], s[j] = s[j], s[i]
    out = bytearray(len(data))
    i = j = 0
    for k in range(len(data)):
        i = (i + 1) & 0xFF
        j = (j + s[i]) & 0xFF
        s[i], s[j] = s[j], s[i]
        out[k] = data[k] ^ s[(s[i] + s[j]) & 0xFF]
    return bytes(out)


def _md5(data: bytes) -> bytes:
    import hashlib  # stdlib; imported lazily to keep the module header lean
    return hashlib.md5(data).digest()


class _StdSecurity:
    """R2/R3/R4 (RC4) standard security handler with the empty password."""

    __slots__ = ("key", "ok", "reason", "r", "v", "length", "per_obj")

    def __init__(self, doc: "Document", enc: dict) -> None:
        self.ok = False
        self.reason = ""
        self.key = b""
        self.per_obj = True
        try:
            self.v = int(doc.get(enc.get("V", 0)) or 0)
        except Exception:
            self.v = 0
        try:
            self.r = int(doc.get(enc.get("R", 2)) or 2)
        except Exception:
            self.r = 2
        try:
            self.length = int(doc.get(enc.get("Length", 40)) or 40)
        except Exception:
            self.length = 40
        if self.r >= 5 or self.v >= 5:
            self.reason = ("encrypted with AES-256 (R%d/V%d); a password is "
                           "required" % (self.r, self.v))
            return
        cf = doc.get(enc.get("CF"))
        stmf = str(doc.get(enc.get("StmF", "Identity")))
        if isinstance(cf, dict) and stmf not in ("Identity", ""):
            sub = doc.get(cf.get(stmf))
            if isinstance(sub, dict):
                cfm = str(sub.get("CFM", "None"))
                if cfm in ("AESV2", "AESV3"):
                    self.reason = "encrypted with AES (%s); not supported" % cfm
                    return
        o = doc.get(enc.get("O"))
        u = doc.get(enc.get("U"))
        p = doc.get(enc.get("P", 0))
        if not isinstance(o, bytes) or not isinstance(u, bytes):
            self.reason = "malformed /Encrypt dictionary"
            return
        try:
            pint = int(p) & 0xFFFFFFFF
        except Exception:
            pint = 0
        em = enc.get("EncryptMetadata", True)
        if em is None:
            em = True
        ids = doc.trailer.get("ID")
        id0 = b""
        if isinstance(ids, list) and ids and isinstance(ids[0], bytes):
            id0 = ids[0]
        n = 5 if self.r == 2 else max(5, min(16, self.length // 8))

        def user_key(pw: bytes) -> bytes:
            h = _md5(pw + _PAD[:max(0, 32 - len(pw))] + o[:32] +
                     struct.pack("<I", pint) + id0 +
                     (b"\xff\xff\xff\xff" if (self.r >= 4 and not em) else b""))
            key = h
            if self.r >= 3:
                for _ in range(50):
                    key = _md5(key[:n])
            return key[:n]

        def check_user(key: bytes) -> bool:
            if self.r == 2:
                val = _rc4(key, _PAD)
            else:
                val = _rc4(key, _md5(_PAD + id0))
                for i in range(1, 20):
                    kx = bytes(b ^ i for b in key)
                    val = _rc4(kx, val)
            return val[:16] == u[:16] and (self.r == 2 or len(u) >= 16)

        key = user_key(b"")
        if check_user(key):
            self.key = key
            self.ok = True
            return
        # try the empty password as the owner password as well
        try:
            okey = user_key(b"")
            h = _md5(b"" + _PAD[:32])
            if self.r >= 3:
                for _ in range(50):
                    h = _md5(h[:n])
            okey = h[:n]
            user_pw = _rc4(okey, o[:32])
            if self.r >= 3:
                for i in range(1, 20):
                    kx = bytes(b ^ i for b in okey)
                    user_pw = _rc4(kx, user_pw)
            key = user_key(user_pw[:32])
            if check_user(key):
                self.key = key
                self.ok = True
                return
        except Exception:
            pass
        self.reason = "user password required (empty password did not decrypt)"

    def obj_key(self, num: int, gen: int) -> bytes:
        extra = self.key + struct.pack("<I", num)[:3] + struct.pack("<I", gen)[:2]
        return _md5(extra)[:min(len(self.key) + 5, 16)]

    def decrypt_string(self, data: bytes, num: int, gen: int) -> bytes:
        if not data or not self.ok:
            return data
        try:
            return _rc4(self.key[:16], data) if len(self.key) == 5 else \
                _rc4(self.obj_key(num, gen), data)
        except Exception:
            return data

    def decrypt_stream(self, data: bytes, num: int, gen: int) -> bytes:
        if not data or not self.ok:
            return data
        try:
            return _rc4(self.obj_key(num, gen), data)
        except Exception:
            return data


# --------------------------------------------------------------------------
# glyph name -> unicode
# --------------------------------------------------------------------------

_GLYPH: Dict[str, str] = {}


def _init_glyph_names() -> None:
    g = _GLYPH
    ascii_names = (
        "space|exclam|quotedbl|numbersign|dollar|percent|ampersand|quoteright|"
        "parenleft|parenright|asterisk|plus|comma|hyphen|period|slash|"
        "zero|one|two|three|four|five|six|seven|eight|nine|colon|semicolon|"
        "less|equal|greater|question|at|A|B|C|D|E|F|G|H|I|J|K|L|M|N|O|P|Q|"
        "R|S|T|U|V|W|X|Y|Z|bracketleft|backslash|bracketright|asciicircum|"
        "underscore|quoteleft|a|b|c|d|e|f|g|h|i|j|k|l|m|n|o|p|q|r|s|t|u|v|"
        "w|x|y|z|braceleft|bar|braceright|asciitilde"
    ).split("|")
    for i, nm in enumerate(ascii_names):
        g[nm] = chr(32 + i)
    extra = {
        "exclamdown": "\u00a1", "cent": "\u00a2", "sterling": "\u00a3", "fraction": "\u2044",
        "yen": "\u00a5", "florin": "\u0192", "section": "\u00a7", "currency": "\u00a4",
        "quotesingle": "'", "quotedblleft": "\u201c", "guillemotleft": "\u00ab", "guilsinglleft": "\u2039",
        "guilsinglright": "\u203a", "fi": "\ufb01", "fl": "\ufb02", "ff": "\ufb00",
        "ffi": "\ufb03", "ffl": "\ufb04", "endash": "\u2013", "dagger": "\u2020",
        "daggerdbl": "\u2021", "periodcentered": "\u00b7", "paragraph": "\u00b6", "bullet": "\u2022",
        "quotesinglbase": "\u201a", "quotedblbase": "\u201e", "quotedblright": "\u201d", "guillemotright": "\u00bb",
        "ellipsis": "\u2026", "perthousand": "\u2030", "questiondown": "\u00bf", "grave": "\u0060",
        "acute": "\u00b4", "circumflex": "\u02c6", "tilde": "\u02dc", "macron": "\u00af",
        "breve": "\u02d8", "dotaccent": "\u02d9", "dieresis": "\u00a8", "ring": "\u02da",
        "cedilla": "\u00b8", "hungarumlaut": "\u02dd", "ogonek": "\u02db", "caron": "\u02c7",
        "emdash": "\u2014", "AE": "\u00c6", "ordfeminine": "\u00aa", "Lslash": "\u0141",
        "Oslash": "\u00d8", "OE": "\u0152", "ordmasculine": "\u00ba", "ae": "\u00e6",
        "dotlessi": "\u0131", "lslash": "\u0142", "oslash": "\u00f8", "oe": "\u0153",
        "germandbls": "\u00df", "Agrave": "\u00c0", "Aacute": "\u00c1", "Acircumflex": "\u00c2",
        "Atilde": "\u00c3", "Adieresis": "\u00c4", "Aring": "\u00c5", "Ccedilla": "\u00c7",
        "Egrave": "\u00c8", "Eacute": "\u00c9", "Ecircumflex": "\u00ca", "Edieresis": "\u00cb",
        "Igrave": "\u00cc", "Iacute": "\u00cd", "Icircumflex": "\u00ce", "Idieresis": "\u00cf",
        "Eth": "\u00d0", "Ntilde": "\u00d1", "Ograve": "\u00d2", "Oacute": "\u00d3",
        "Ocircumflex": "\u00d4", "Otilde": "\u00d5", "Odieresis": "\u00d6", "multiply": "\u00d7",
        "Ugrave": "\u00d9", "Uacute": "\u00da", "Ucircumflex": "\u00db", "Udieresis": "\u00dc",
        "Yacute": "\u00dd", "Thorn": "\u00de", "agrave": "\u00e0", "aacute": "\u00e1",
        "acircumflex": "\u00e2", "atilde": "\u00e3", "adieresis": "\u00e4", "aring": "\u00e5",
        "ccedilla": "\u00e7", "egrave": "\u00e8", "eacute": "\u00e9", "ecircumflex": "\u00ea",
        "edieresis": "\u00eb", "igrave": "\u00ec", "iacute": "\u00ed", "icircumflex": "\u00ee",
        "idieresis": "\u00ef", "eth": "\u00f0", "ntilde": "\u00f1", "ograve": "\u00f2",
        "oacute": "\u00f3", "ocircumflex": "\u00f4", "otilde": "\u00f5", "odieresis": "\u00f6",
        "divide": "\u00f7", "ugrave": "\u00f9", "uacute": "\u00fa", "ucircumflex": "\u00fb",
        "udieresis": "\u00fc", "yacute": "\u00fd", "thorn": "\u00fe", "ydieresis": "\u00ff",
        "logicalnot": "\u00ac", "onequarter": "\u00bc", "onehalf": "\u00bd", "threequarters": "\u00be",
        "twosuperior": "\u00b2", "threesuperior": "\u00b3", "onesuperior": "\u00b9", "brokenbar": "\u00a6",
        "registered": "\u00ae", "copyright": "\u00a9", "degree": "\u00b0", "plusminus": "\u00b1",
        "mu": "\u00b5", "trademark": "\u2122", "Euro": "\u20ac", "minus": "\u2212",
        "infinity": "\u221e", "notequal": "\u2260", "lessequal": "\u2264", "greaterequal": "\u2265",
        "approxequal": "\u2248", "equivalence": "\u2261", "proportional": "\u221d", "element": "\u2208",
        "notelement": "\u2209", "intersection": "\u2229", "union": "\u222a", "subset": "\u2282",
        "superset": "\u2283", "reflexsubset": "\u2286", "reflexsuperset": "\u2287", "emptyset": "\u2205",
        "forall": "\u2200", "existential": "\u2203", "gradient": "\u2207", "nabla": "\u2207",
        "partialdiff": "\u2202", "summation": "\u2211", "sum": "\u2211", "summationdisplay": "\u2211",
        "sumdisplay": "\u2211", "product": "\u220f", "productdisplay": "\u220f", "radical": "\u221a",
        "radicaldisplay": "\u221a", "arrowright": "\u2192", "arrowleft": "\u2190", "arrowup": "\u2191",
        "arrowdown": "\u2193", "arrowboth": "\u2194", "arrowdblright": "\u21d2", "arrowdblleft": "\u21d0",
        "arrowdblboth": "\u21d4", "arrowdblup": "\u21d1", "arrowdbldown": "\u21d3", "circlemultiply": "\u2297",
        "circleplus": "\u2295", "dotmath": "\u22c5", "asteriskmath": "\u2217", "logicaland": "\u2227",
        "logicalor": "\u2228", "therefore": "\u2234", "perpendicular": "\u22a5", "angle": "\u2220",
        "triangle": "\u25b3", "star": "\u2606", "lozenge": "\u25ca", "club": "\u2663",
        "diamond": "\u2666", "heart": "\u2665", "spade": "\u2660", "carriagereturn": "\u21b5",
        "aleph": "\u2135", "weierstrass": "\u2118", "Ifraktur": "\u2111", "Rfraktur": "\u211c",
        "integral": "\u222b", "integraldisplay": "\u222b", "contourintegral": "\u222e", "alpha": "\u03b1",
        "beta": "\u03b2", "gamma": "\u03b3", "delta": "\u03b4", "epsilon": "\u03b5",
        "epsilon1": "\u03b5", "zeta": "\u03b6", "eta": "\u03b7", "theta": "\u03b8",
        "theta1": "\u03d1", "iota": "\u03b9", "kappa": "\u03ba", "lambda": "\u03bb",
        "mu1": "\u03bc", "nu": "\u03bd", "xi": "\u03be", "omicron": "\u03bf",
        "pi": "\u03c0", "pi1": "\u03d6", "rho": "\u03c1", "sigma": "\u03c3",
        "sigma1": "\u03c2", "tau": "\u03c4", "upsilon": "\u03c5", "phi": "\u03c6",
        "phi1": "\u03d5", "chi": "\u03c7", "psi": "\u03c8", "omega": "\u03c9",
        "omega1": "\u03c9", "Alpha": "\u0391", "Beta": "\u0392", "Gamma": "\u0393",
        "Delta": "\u0394", "Epsilon": "\u0395", "Zeta": "\u0396", "Eta": "\u0397",
        "Theta": "\u0398", "Iota": "\u0399", "Kappa": "\u039a", "Lambda": "\u039b",
        "Mu": "\u039c", "Nu": "\u039d", "Xi": "\u039e", "Omicron": "\u039f",
        "Pi": "\u03a0", "Rho": "\u03a1", "Sigma": "\u03a3", "Tau": "\u03a4",
        "Upsilon": "\u03a5", "Phi": "\u03a6", "Chi": "\u03a7", "Psi": "\u03a8",
        "Omega": "\u03a9", "Upsilon1": "\u03d2", "sigma2": "\u03c2", "degree1": "\u00b0",
        "dotlessj": "\u0237", "minute": "\u2032", "second": "\u2033", "overline": "\u203e",
        "underscore1": "_", "space1": " ", "blank": " ", "sfthyphen": "\u00ad",
        "hyphenchar": "-", "epsilonlunate": "\u03f5", "asuperior": "a", "bsuperior": "b",
        "esuperior": "e", "nsuperior": "\u207f", "lsuperior": "l", "rsuperior": "r",
        "tsuperior": "t", "osuperior": "o",
    }
    g.update(extra)


_init_glyph_names()

# built-in Symbol font encoding for the codes that carry maths (0x20..0xFE)
_SYMBOL_ENC = {
    0x22: "\u2200", 0x24: "\u2203", 0x27: "\u220b", 0x2A: "\u2217",
    0x2D: "\u2212", 0x40: "\u2245", 0x41: "\u0391", 0x42: "\u0392",
    0x43: "\u03a7", 0x44: "\u0394", 0x45: "\u0395", 0x46: "\u03a6",
    0x47: "\u0393", 0x48: "\u0397", 0x49: "\u0399", 0x4A: "\u03d1",
    0x4B: "\u039a", 0x4C: "\u039b", 0x4D: "\u039c", 0x4E: "\u039d",
    0x4F: "\u039f", 0x50: "\u03a0", 0x51: "\u0398", 0x52: "\u03a1",
    0x53: "\u03a3", 0x54: "\u03a4", 0x55: "\u03a5", 0x56: "\u03c2",
    0x57: "\u03a9", 0x58: "\u039e", 0x59: "\u03a8", 0x5A: "\u0396",
    0x5C: "\u2234", 0x5E: "\u22a5", 0x5F: "\u203e", 0x60: "\u203e",
    0x61: "\u03b1", 0x62: "\u03b2", 0x63: "\u03c7", 0x64: "\u03b4",
    0x65: "\u03b5", 0x66: "\u03c6", 0x67: "\u03b3", 0x68: "\u03b7",
    0x69: "\u03b9", 0x6A: "\u03d5", 0x6B: "\u03ba", 0x6C: "\u03bb",
    0x6D: "\u03bc", 0x6E: "\u03bd", 0x6F: "\u03bf", 0x70: "\u03c0",
    0x71: "\u03b8", 0x72: "\u03c1", 0x73: "\u03c3", 0x74: "\u03c4",
    0x75: "\u03c5", 0x76: "\u03d6", 0x77: "\u03c9", 0x78: "\u03be",
    0x79: "\u03c8", 0x7A: "\u03b6", 0xA3: "\u2264", 0xA5: "\u221e",
    0xB1: "\u00b1", 0xB3: "\u2265", 0xB4: "\u00d7", 0xB7: "\u2022",
    0xB8: "\u00f7", 0xB9: "\u2260", 0xBA: "\u2261", 0xBB: "\u2248",
    0xBC: "\u2026", 0xC5: "\u2295", 0xC6: "\u2205", 0xC7: "\u2229",
    0xC8: "\u222a", 0xC9: "\u2283", 0xCA: "\u2287", 0xCB: "\u2284",
    0xCC: "\u2282", 0xCD: "\u2286", 0xCE: "\u2208", 0xCF: "\u2209",
    0xD0: "\u2220", 0xD1: "\u2207", 0xD2: "\u00ae", 0xD3: "\u00a9",
    0xD4: "\u2122", 0xD5: "\u220f", 0xD6: "\u221a", 0xD7: "\u22c5",
    0xD8: "\u00ac", 0xD9: "\u2227", 0xDA: "\u2228", 0xDB: "\u21d4",
    0xDC: "\u21d0", 0xDD: "\u21d1", 0xDE: "\u21d2", 0xDF: "\u21d3",
    0xE0: "\u25ca", 0xE5: "\u2211", 0xF2: "\u222b",
}
_ZAPF_ENC = {
    0x61: "\u2701", 0x62: "\u2702", 0x63: "\u2703", 0x64: "\u2704",
    0x65: "\u260e", 0x6A: "\u2706", 0x6C: "\u2708", 0x73: "\u2709",
    0x74: "\u261b", 0x76: "\u2713", 0x77: "\u2714", 0x7A: "\u2726",
    0x6E: "\u25a0", 0x6F: "\u25a1", 0x70: "\u25b2", 0x71: "\u25bc",
    0x75: "\u2663", 0xA1: "\u2761",
}


def _build_winansi() -> Dict[int, str]:
    t: Dict[int, str] = {}
    for c in range(32, 256):
        try:
            ch = bytes([c]).decode("cp1252")
        except Exception:
            continue
        if ord(ch) == 0x7F:
            continue
        if ord(ch) < 0x20:
            continue
        t[c] = ch
    for c, ch in ((0x27, "\u2019"), (0x60, "\u2018")):
        t.setdefault(c, ch)
    return t


def _build_macroman() -> Dict[int, str]:
    t: Dict[int, str] = {}
    for c in range(32, 256):
        try:
            ch = bytes([c]).decode("mac_roman")
        except Exception:
            continue
        if ord(ch) < 0x20 or ord(ch) == 0x7F:
            continue
        t[c] = ch
    return t


_STANDARD_EXTRA = {
    0xA1: "\u00a1", 0xA2: "\u00a2", 0xA3: "\u00a3", 0xA4: "\u2044",
    0xA5: "\u00a5", 0xA6: "\u0192", 0xA7: "\u00a7", 0xA8: "\u00a4",
    0xA9: "'", 0xAA: "\u201c", 0xAB: "\u00ab", 0xAC: "\u2039",
    0xAD: "\u203a", 0xAE: "\ufb01", 0xAF: "\ufb02", 0xB1: "\u2013",
    0xB2: "\u2020", 0xB3: "\u2021", 0xB4: "\u00b7", 0xB6: "\u00b6",
    0xB7: "\u2022", 0xB8: "\u201a", 0xB9: "\u201e", 0xBA: "\u201d",
    0xBB: "\u00bb", 0xBC: "\u2026", 0xBD: "\u2030", 0xBF: "\u00bf",
    0xD0: "\u2014", 0xE1: "\u00c6", 0xE3: "\u00aa", 0xE8: "\u0141",
    0xE9: "\u00d8", 0xEA: "\u0152", 0xEB: "\u00ba", 0xF1: "\u00e6",
    0xF5: "\u0131", 0xF8: "\u0142", 0xF9: "\u00f8", 0xFA: "\u0153",
    0xFB: "\u00df",
}


def _build_standard() -> Dict[int, str]:
    t: Dict[int, str] = {c: chr(c) for c in range(32, 127)}
    t.update(_STANDARD_EXTRA)
    return t


_WINANSI = _build_winansi()
_MACROMAN = _build_macroman()
_STANDARD = _build_standard()

# standard-14 metrics (winAnsi code 32..126 -> width/1000)
_HELV_W = (
    278, 278, 355, 556, 556, 889, 667, 191, 333, 333, 389, 584, 278, 333, 278,
    278, 556, 556, 556, 556, 556, 556, 556, 556, 556, 556, 278, 278, 584, 584,
    584, 556, 1015, 667, 667, 722, 722, 667, 611, 778, 722, 278, 500, 667, 556,
    833, 722, 778, 667, 778, 722, 667, 611, 722, 667, 944, 667, 667, 611, 278,
    278, 278, 469, 556, 333, 556, 556, 500, 556, 556, 278, 556, 556, 222, 222,
    500, 222, 833, 556, 556, 556, 556, 333, 500, 278, 556, 500, 722, 500, 500,
    500, 334, 260, 334, 584,
)
_TIMES_W = (
    250, 333, 408, 500, 500, 833, 778, 180, 333, 333, 500, 564, 250, 333, 250,
    278, 500, 500, 500, 500, 500, 500, 500, 500, 500, 500, 278, 278, 564, 564,
    564, 444, 921, 722, 667, 667, 722, 611, 556, 722, 722, 333, 389, 722, 611,
    889, 722, 722, 556, 722, 667, 556, 611, 722, 722, 944, 722, 722, 611, 333,
    278, 333, 469, 500, 333, 444, 500, 444, 500, 444, 333, 500, 500, 278, 278,
    500, 278, 778, 500, 500, 500, 500, 333, 389, 278, 500, 500, 722, 500, 500,
    444, 480, 200, 480, 541,
)
_BOLD_HELV_W = (
    278, 333, 474, 556, 556, 889, 722, 238, 333, 333, 389, 584, 278, 333, 278,
    278, 556, 556, 556, 556, 556, 556, 556, 556, 556, 556, 333, 333, 584, 584,
    584, 611, 975, 722, 722, 722, 722, 667, 611, 778, 722, 278, 556, 722, 611,
    833, 722, 778, 667, 778, 722, 667, 611, 722, 667, 944, 667, 667, 611, 333,
    278, 333, 584, 556, 333, 556, 611, 556, 611, 556, 333, 611, 611, 278, 278,
    556, 278, 889, 611, 611, 611, 611, 389, 556, 333, 611, 556, 778, 556, 556,
    500, 389, 280, 389, 584,
)
_BOLD_TIMES_W = (
    250, 333, 555, 500, 500, 1000, 833, 278, 333, 333, 500, 570, 250, 333, 250,
    278, 500, 500, 500, 500, 500, 500, 500, 500, 500, 500, 333, 333, 570, 570,
    570, 500, 930, 722, 667, 722, 722, 667, 611, 778, 778, 389, 500, 778, 667,
    944, 722, 778, 611, 778, 722, 556, 667, 722, 722, 1000, 722, 722, 667, 333,
    278, 333, 581, 500, 333, 500, 556, 444, 556, 444, 333, 500, 556, 278, 333,
    556, 278, 833, 556, 500, 556, 556, 444, 389, 333, 556, 500, 722, 500, 500,
    444, 394, 220, 394, 520,
)


# --------------------------------------------------------------------------
# ToUnicode CMap
# --------------------------------------------------------------------------

_HEX_RE = re.compile(r"<([0-9A-Fa-f\s]*)>")


def _utf16be(raw: bytes) -> str:
    if not raw:
        return ""
    if len(raw) % 2 == 0:
        try:
            return raw.decode("utf-16-be")
        except Exception:
            pass
    try:
        return raw.decode("latin-1")
    except Exception:
        return ""


def _hexcode(group: str) -> Optional[int]:
    try:
        return int(re.sub(r"\s", "", group), 16)
    except Exception:
        return None


def parse_tounicode(data: bytes) -> Dict[int, str]:
    """Parse a /ToUnicode CMap: bfchar, bfrange (scalar and array forms)."""
    src = data.decode("latin-1", "replace")
    out: Dict[int, str] = {}
    for m in re.finditer(r"beginbfchar(.*?)endbfchar", src, re.S):
        toks = _HEX_RE.findall(m.group(1))
        for i in range(0, len(toks) - 1, 2):
            code = _hexcode(toks[i])
            if code is None:
                continue
            dst = _unhex_str(toks[i + 1])
            if dst:
                out[code] = _utf16be(dst)
    for m in re.finditer(r"beginbfrange(.*?)endbfrange", src, re.S):
        body = m.group(1)
        n = len(body)
        pos = 0
        while True:
            m1 = _HEX_RE.search(body, pos)
            if not m1:
                break
            m2 = _HEX_RE.search(body, m1.end())
            if not m2:
                break
            lo = _hexcode(m1.group(1))
            hi = _hexcode(m2.group(1))
            if lo is None or hi is None or hi < lo or hi - lo > 0x10000:
                pos = m2.end()
                continue
            j = m2.end()
            while j < n and body[j] in " \t\r\n":
                j += 1
            if j < n and body[j] == "[":
                close = body.find("]", j)
                span = body[j:close if close >= 0 else n]
                for idx, d in enumerate(_HEX_RE.findall(span)):
                    if lo + idx <= hi:
                        raw = _unhex_str(d)
                        if raw:
                            out[lo + idx] = _utf16be(raw)
                pos = (close + 1) if close >= 0 else n
            else:
                m3 = _HEX_RE.search(body, j)
                if not m3:
                    break
                base = _unhex_str(m3.group(1))
                if len(base) == 2 and hi > lo:
                    bv = int.from_bytes(base, "big")
                    for code in range(lo, hi + 1):
                        out[code] = _utf16be((bv + (code - lo)).to_bytes(2, "big"))
                elif base:
                    for code in range(lo, hi + 1):
                        out[code] = _utf16be(base)
                pos = m3.end()
    return out


def _unhex_str(s: str) -> bytes:
    s = re.sub(r"\s", "", s)
    if len(s) & 1:
        s += "0"
    try:
        return binascii.unhexlify(s.encode("ascii"))
    except Exception:
        return b""


# --------------------------------------------------------------------------
# fonts
# --------------------------------------------------------------------------

class FontInfo:
    """Cached, decoded view of one PDF font dictionary."""

    __slots__ = ("d", "doc", "subtype", "base", "raw_base", "two_byte",
                 "tounicode", "enc", "widths", "default_width", "ascent",
                 "descent", "flags", "bold", "italic", "name", "_std",
                 "_enc_known")

    def __init__(self, d: dict, doc: "Document") -> None:
        self.d = d
        self.doc = doc
        self.subtype = str(d.get("Subtype") or "")
        raw = str(d.get("BaseFont") or "")
        self.raw_base = raw
        self.base = re.sub(r"^[A-Z]{6}\+", "", raw)
        self.two_byte = False
        self.tounicode: Dict[int, str] = {}
        self.enc: Dict[int, str] = {}
        self.widths: Dict[int, float] = {}
        self.default_width = 0.0
        self.ascent = 750.0
        self.descent = -220.0
        self.flags = 0
        self.bold = False
        self.italic = False
        self.name = self.base or raw or "unknown"
        self._std = None
        self._enc_known = False
        try:
            self._build()
        except Exception:
            pass
        low = self.base.lower()
        self.bold = bool(self.flags & 0x40000) or ("bold" in low) or ("black" in low)
        self.italic = bool(self.flags & 0x40) or ("italic" in low) or ("oblique" in low)

    # -- building ---------------------------------------------------------
    def _build(self) -> None:
        doc = self.doc
        d = self.d
        tu = d.get("ToUnicode")
        if tu is not None:
            stm = doc.get(tu)
            if isinstance(stm, Stream):
                data = stm.data()
                if data:
                    self.tounicode = parse_tounicode(data)
        if self.subtype in ("Type0", "CIDFontType0", "CIDFontType2") or \
                "DescendantFonts" in d:
            self._build_type0()
        else:
            self._build_simple()

    def _descendant(self):
        d = self.d
        df = d.get("DescendantFonts")
        if isinstance(df, list) and df:
            obj = self.doc.get(df[0])
            if isinstance(obj, dict):
                return obj
        return None

    def _descriptor(self, src: dict):
        fd = src.get("FontDescriptor")
        if fd is not None:
            obj = self.doc.get(fd)
            if isinstance(obj, dict):
                return obj
        return None

    def _build_type0(self) -> None:
        doc = self.doc
        d = self.d
        self.two_byte = True
        enc = d.get("Encoding")
        if isinstance(enc, Stream):
            cmap = enc.data() or b""
            self.two_byte = self._codespace_two_byte(cmap)
            extra = parse_tounicode(cmap)
            for k, v in extra.items():
                self.tounicode.setdefault(k, v)
        elif isinstance(enc, (str, Name)):
            self.two_byte = True
        df = self._descendant() or d
        try:
            self.default_width = float(doc.get(df.get("DW", 1000)) or 1000)
        except Exception:
            self.default_width = 1000.0
        w = doc.get(df.get("W"))
        if isinstance(w, list):
            i = 0
            n = len(w)
            while i < n:
                c = w[i]
                if not isinstance(c, (int, float)):
                    i += 1
                    continue
                if i + 1 >= n:
                    break
                nxt = w[i + 1]
                if isinstance(nxt, list):
                    for j, ww in enumerate(nxt):
                        if isinstance(ww, (int, float)):
                            self.widths[int(c) + j] = float(ww)
                    i += 2
                else:
                    if i + 2 >= n:
                        break
                    ww = w[i + 2]
                    if isinstance(ww, (int, float)):
                        lo, hi = int(c), int(nxt)
                        if 0 <= hi - lo <= 65535:
                            for cc in range(lo, hi + 1):
                                self.widths[cc] = float(ww)
                    i += 3
        desc = self._descriptor(df) or self._descriptor(d)
        self._read_descriptor(desc)
        if not self.widths:
            self._apply_std14()

    def _codespace_two_byte(self, cmap: bytes) -> bool:
        m = re.search(rb"begincodespacerange(.*?)endcodespacerange", cmap, re.S)
        if not m:
            return True
        body = m.group(1)
        spans = _HEX_RE.findall(body.decode("latin-1", "replace"))
        one = two = False
        for s in spans:
            try:
                n = len(re.sub(r"\s", "", s)) // 2
            except Exception:
                continue
            if n == 1:
                one = True
            elif n == 2:
                two = True
        if two and not one:
            return True
        return two or not one

    def _read_descriptor(self, desc) -> None:
        if not isinstance(desc, dict):
            return
        try:
            if "Ascent" in desc:
                self.ascent = float(self.doc.get(desc["Ascent"]) or 750)
            if "Descent" in desc:
                self.descent = float(self.doc.get(desc["Descent"]) or -220)
            if "Flags" in desc:
                self.flags = int(self.doc.get(desc["Flags"]) or 0)
            if "MissingWidth" in desc and not self.widths:
                self.default_width = float(self.doc.get(desc["MissingWidth"]) or 0)
        except Exception:
            pass
        if self.ascent <= 0:
            self.ascent = 750.0

    def _build_simple(self) -> None:
        doc = self.doc
        d = self.d
        self._build_encoding()
        ws = doc.get(d.get("Widths"))
        first = doc.get(d.get("FirstChar"))
        if isinstance(ws, list):
            try:
                base = int(first) if isinstance(first, (int, float)) else 0
            except Exception:
                base = 0
            for i, w in enumerate(ws):
                if isinstance(w, (int, float)):
                    self.widths[base + i] = float(w)
        desc = self._descriptor(d)
        self._read_descriptor(desc)
        if not self.widths:
            self._apply_std14()

    def _build_encoding(self) -> None:
        doc = self.doc
        d = self.d
        enc = doc.get(d.get("Encoding"))
        base = None
        diffs: Dict[int, str] = {}
        if isinstance(enc, (str, Name)):
            base = str(enc)
        elif isinstance(enc, dict):
            b = doc.get(enc.get("BaseEncoding"))
            if isinstance(b, (str, Name)):
                base = str(b)
            arr = doc.get(enc.get("Differences"))
            if isinstance(arr, list):
                code = 0
                for it in arr:
                    if isinstance(it, (int, float)):
                        code = int(it)
                    elif isinstance(it, (str, Name)):
                        diffs[code] = str(it)
                        code += 1
        low = self.base.lower()
        declared = base is not None or isinstance(enc, dict)
        if base in ("Symbol",) or (base is None and low == "symbol"):
            self.enc.update(_SYMBOL_ENC)
            self._enc_known = True
        elif base in ("ZapfDingbats",) or (base is None and "zapf" in low):
            self.enc.update(_ZAPF_ENC)
            self._enc_known = True
        elif base in ("WinAnsiEncoding", "PDFDocEncoding"):
            self.enc.update(_WINANSI)
            self._enc_known = True
        elif base in ("MacRomanEncoding", "MacExpertEncoding"):
            self.enc.update(_MACROMAN)
            self._enc_known = True
        elif base is not None and base.endswith("Encoding"):
            self.enc.update(_STANDARD)
            self._enc_known = True
        elif declared and base is None:
            # /Differences without /BaseEncoding: standard encoding is implied
            self.enc.update(_STANDARD)
            self._enc_known = True
        for code, nm in diffs.items():
            ch = _GLYPH.get(nm)
            if ch is not None:
                self.enc[code] = ch
                self._enc_known = True
            elif len(nm) == 1:
                self.enc[code] = nm

    def _apply_std14(self) -> None:
        low = self.base.lower()
        tbl = None
        if "helvetica" in low or "arial" in low or "nimbussans" in low:
            tbl = _BOLD_HELV_W if self.bold else _HELV_W
        elif "times" in low or "roman" in low or "nimbusrom" in low:
            tbl = _BOLD_TIMES_W if self.bold else _TIMES_W
        elif "courier" in low or "mono" in low:
            self._std = 600
            return
        if tbl is not None:
            self._std = tbl

    # -- lookup -----------------------------------------------------------
    def width(self, code: int) -> float:
        w = self.widths.get(code)
        if w is not None:
            return w
        if self._std is not None:
            if self._std == 600:
                return 600.0
            if 32 <= code <= 126:
                return float(self._std[code - 32])
        dw = self.default_width
        if dw:
            return dw
        if not self.two_byte and 32 <= code < 127:
            return 500.0
        if not self.widths:
            return 500.0
        return 0.0

    def decode(self, code: int) -> Tuple[str, bool]:
        t = self.tounicode.get(code)
        if t is not None and t != "\u0000":
            return t, True
        e = self.enc.get(code)
        if e is not None:
            return e, self._enc_known or code in self.enc
        if self.two_byte:
            if 0x20 <= code <= 0xFFFF:
                try:
                    return chr(code), False
                except Exception:
                    return "", False
            return "", False
        if code in (9, 10, 13):
            return " ", False
        if 32 <= code < 0x7F:
            return chr(code), False
        if code >= 0xA0:
            try:
                return bytes([code]).decode("cp1252"), False
            except Exception:
                return chr(code), False
        if code == 0xA0:
            return " ", False
        return "", False


# --------------------------------------------------------------------------
# content stream interpreter
# --------------------------------------------------------------------------

def _mmul(m, n):
    a, b, c, d, e, f = m
    A, B, C, D, E, F = n
    return (a * A + b * C, a * B + b * D, c * A + d * C, c * B + d * D,
            e * A + f * C + E, e * B + f * D + F)


def _mapply(m, x, y):
    a, b, c, d, e, f = m
    return (a * x + c * y + e, b * x + d * y + f)


class _Interp:
    """Interprets one content stream (page content or a form XObject)."""

    def __init__(self, page: "Page", resources, ctm, depth: int = 0) -> None:
        self.page = page
        self.res = resources if isinstance(resources, dict) else {}
        self.gs = [1.0, 0.0, 0.0, 1.0, 0.0, 0.0]
        self.ctm = ctm
        self.stack: List[tuple] = []
        self.lw = 1.0
        self.tc = 0.0
        self.tw = 0.0
        self.tz = 100.0
        self.tl = 0.0
        self.ts = 0.0
        self.tr = 0
        self.font = None
        self.fsize = 0.0
        self.tm = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
        self.tlm = self.tm
        self.path: List[list] = []
        self.cur: Optional[list] = None
        self.kind_hint: Dict[int, str] = {}
        self.depth = depth
        self.curpath_index = 0

    # -- helpers ----------------------------------------------------------
    def _font(self, name: str) -> Optional[FontInfo]:
        fonts = self.res.get("Font")
        if not isinstance(fonts, dict):
            return None
        f = fonts.get(name)
        if f is None:
            return None
        obj = self.page.doc.get(f)
        if not isinstance(obj, dict):
            return None
        return self.page.doc.font_info(obj)

    def _xobject(self, name: str):
        xo = self.res.get("XObject")
        if not isinstance(xo, dict):
            return None, None
        x = xo.get(name)
        if x is None:
            return None, None
        return self.page.doc.get(x), x

    # -- main loop --------------------------------------------------------
    def run(self, data: bytes) -> None:
        lx = Lexer(data, 0, refs=False)
        ops: List[Any] = []
        n = len(data)
        while True:
            if lx.pos >= n:
                break
            try:
                tok = lx.parse()
            except MinipdfError:
                break
            except Exception:
                break
            if isinstance(tok, Keyword):
                if tok.value == b"BI":
                    self._inline_image(lx, ops)
                else:
                    try:
                        self.op(tok.value, ops)
                    except Exception:
                        pass
                ops = []
            elif tok is None and lx.pos >= n:
                ops.append(tok)
            else:
                ops.append(tok)
            if len(ops) > 512:
                del ops[:256]

    def op(self, o: bytes, a: list) -> None:
        if o == b"q":
            self.stack.append((self.ctm, self.lw))
        elif o == b"Q":
            if self.stack:
                self.ctm, self.lw = self.stack.pop()
        elif o == b"cm" and len(a) >= 6:
            self.ctm = _mmul(_nums6(a), self.ctm)
        elif o == b"w" and a:
            self.lw = _f(a[0], 1.0)
        elif o == b"BT":
            self.tm = self.tlm = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
        elif o == b"ET":
            pass
        elif o == b"Tf" and len(a) >= 2:
            self.font = self._font(str(a[0]))
            self.fsize = _f(a[1], 0.0)
        elif o == b"Td" and len(a) >= 2:
            self._td(_f(a[0]), _f(a[1]))
        elif o == b"TD" and len(a) >= 2:
            self.tl = -_f(a[1])
            self._td(_f(a[0]), _f(a[1]))
        elif o == b"Tm" and len(a) >= 6:
            self.tm = self.tlm = _nums6(a)
        elif o == b"T*":
            self._td(0.0, -self.tl)
        elif o == b"Tj" and a:
            self._show(a[-1])
        elif o == b"'" and a:
            self._td(0.0, -self.tl)
            self._show(a[-1])
        elif o == b'"' and len(a) >= 3:
            self.tw = _f(a[0])
            self.tc = _f(a[1])
            self._td(0.0, -self.tl)
            self._show(a[-1])
        elif o == b"TJ" and a and isinstance(a[-1], list):
            self._show_tj(a[-1])
        elif o == b"Tc" and a:
            self.tc = _f(a[0])
        elif o == b"Tw" and a:
            self.tw = _f(a[0])
        elif o == b"Tz" and a:
            self.tz = _f(a[0], 100.0)
        elif o == b"TL" and a:
            self.tl = _f(a[0])
        elif o == b"Ts" and a:
            self.ts = _f(a[0])
        elif o == b"Tr" and a:
            self.tr = int(_f(a[0]))
        elif o in (b"m", b"l") and len(a) >= 2:
            self._path_op(o, a)
        elif o in (b"c", b"v", b"y") and len(a) >= 4:
            self._path_op(o, a)
        elif o == b"h":
            self._close()
        elif o == b"re" and len(a) >= 4:
            self._rect(a)
        elif o in (b"S", b"s", b"f", b"F", b"f*", b"B", b"B*", b"b", b"b*", b"n"):
            self._paint(o)
        elif o == b"W" or o == b"W*":
            pass
        elif o == b"Do" and a:
            self._do(str(a[0]))
        elif o == b"BI":
            raise _InlineImage()

    # -- inline images ----------------------------------------------------
    _II_KEYS = {"W": "Width", "H": "Height", "F": "Filter", "CS": "ColorSpace",
                "BPC": "BitsPerComponent", "D": "Decode", "DP": "DecodeParms",
                "IM": "ImageMask", "I": "Interpolate"}

    def _inline_image(self, lx: Lexer, ops: list) -> None:
        """Skip an ``BI /k v ... ID <data> EI`` block and record the image."""
        buf = lx.buf
        n = lx.end
        d: Dict[str, Any] = {}
        key = None
        for _ in range(64):
            try:
                v = lx.parse()
            except Exception:
                return
            if isinstance(v, Keyword):
                if v.value == b"ID":
                    break
                continue
            if key is None:
                if isinstance(v, (str, Name)):
                    key = self._II_KEYS.get(str(v), str(v))
            else:
                d[key] = v
                key = None
        else:
            return
        i = buf.find(b"EI", lx.pos)
        while i != -1:
            before = buf[i - 1:i] if i > 0 else b" "
            after = buf[i + 2:i + 3]
            if before in _WS and (not after or after in _WS or after in _DELIM):
                break
            i = buf.find(b"EI", i + 1)
        lx.pos = (i + 2) if i != -1 else n
        try:
            _emit_image_dict(self.page, d, self.ctm, "(inline)")
        except Exception:
            pass

    # -- text -------------------------------------------------------------
    def _td(self, tx: float, ty: float) -> None:
        self.tlm = _mmul((1.0, 0.0, 0.0, 1.0, tx, ty), self.tlm)
        self.tm = self.tlm

    def _show_tj(self, arr: list) -> None:
        pending = 0.0
        for item in arr:
            if isinstance(item, (int, float)):
                delta = -float(item) / 1000.0 * self.fsize * (self.tz / 100.0)
                self.tm = _mmul((1.0, 0.0, 0.0, 1.0, delta, 0.0), self.tm)
                pending += abs(delta)
            elif isinstance(item, bytes):
                self._show(item, pending)
                pending = 0.0

    def _show(self, s: Any, gap_before: float = 0.0) -> None:
        if not isinstance(s, bytes):
            return
        font = self.font
        if font is None:
            return
        page = self.page
        size = self.fsize
        hscale = self.tz / 100.0
        tm0 = self.tm
        pen = 0.0
        chars: List[str] = []
        mapped = True
        count = 0
        gap_thresh = 0.2 * max(1.0, abs(size))
        if gap_before >= gap_thresh:
            chars.append(" ")
        codes: Iterable[int]
        if font.two_byte:
            codes = [int.from_bytes(s[i:i + 2], "big") for i in range(0, len(s) - 1, 2)]
        else:
            codes = s
        for code in codes:
            ch, ok = font.decode(code)
            if not ok:
                mapped = False
            if ch:
                chars.append(ch)
            adv = (font.width(code) / 1000.0 * size + self.tc +
                   (self.tw if code == 32 else 0.0)) * hscale
            pen += adv
            count += 1
        self.tm = _mmul((1.0, 0.0, 0.0, 1.0, pen, 0.0), tm0)
        text = "".join(chars)
        if count == 0:
            return
        M = _mmul(tm0, self.ctm)
        scale = math.sqrt(abs(M[0] * M[3] - M[1] * M[2])) or 0.0
        if scale <= 0:
            scale = abs(size) or 1.0
        eff = max(0.1, abs(size) * scale)
        asc = font.ascent / 1000.0 * abs(size) if font.ascent else 0.75 * abs(size)
        desc = font.descent / 1000.0 * abs(size)
        if asc <= 0:
            asc = 0.75 * abs(size)
        if desc >= 0:
            desc = -0.22 * abs(size)
        y_top = self.ts + asc
        y_bot = self.ts + desc
        pts = [_mapply(M, 0.0, y_top), _mapply(M, 0.0, y_bot),
               _mapply(M, pen, y_top), _mapply(M, pen, y_bot)]
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        _x0, _y0, _x1, _y1 = min(xs), min(ys), max(xs), max(ys)
        dx0, dy0 = page.to_display(_x0, _y0)
        dx1, dy1 = page.to_display(_x1, _y1)
        seq = page.next_seq()
        page.runs.append({
            "text": text,
            "x0": min(dx0, dx1), "y0": min(dy0, dy1),
            "x1": max(dx0, dx1), "y1": max(dy0, dy1),
            "size": round(eff, 4),
            "font": font.name,
            "bold": font.bold,
            "italic": font.italic,
            "flags": font.flags,
            "seq": seq,
            "glyph_count": count,
            "mapped": bool(mapped),
        })

    # -- paths ------------------------------------------------------------
    def _path_op(self, o: bytes, a: list) -> None:
        M = self.ctm
        if o == b"m":
            self.cur = [(_mapply(M, _f(a[0]), _f(a[1])))]
            self.path.append(self.cur)
            self.kind_hint[id(self.cur)] = "line"
        elif o == b"l":
            if self.cur is None:
                self.cur = []
                self.path.append(self.cur)
                self.kind_hint[id(self.cur)] = "line"
            self.cur.append(_mapply(M, _f(a[0]), _f(a[1])))
        else:
            if self.cur is None:
                self.cur = []
                self.path.append(self.cur)
            self.kind_hint[id(self.cur)] = "curve"
            if o == b"c":
                self.cur.append(_mapply(M, _f(a[0]), _f(a[1])))
                self.cur.append(_mapply(M, _f(a[2]), _f(a[3])))
                self.cur.append(_mapply(M, _f(a[4]), _f(a[5])))
            elif o == b"v":
                self.cur.append(self.cur[-1] if self.cur else (0.0, 0.0))
                self.cur.append(_mapply(M, _f(a[0]), _f(a[1])))
                self.cur.append(_mapply(M, _f(a[2]), _f(a[3])))
            else:  # y
                self.cur.append(_mapply(M, _f(a[0]), _f(a[1])))
                self.cur.append(_mapply(M, _f(a[2]), _f(a[3])))
                self.cur.append(_mapply(M, _f(a[2]), _f(a[3])))

    def _close(self) -> None:
        if self.cur and len(self.cur) > 1:
            self.cur.append(self.cur[0])
            self.kind_hint[id(self.cur)] = "line"

    def _rect(self, a: list) -> None:
        M = self.ctm
        x, y, w, h = _f(a[0]), _f(a[1]), _f(a[2]), _f(a[3])
        pts = [_mapply(M, x, y), _mapply(M, x + w, y),
               _mapply(M, x + w, y + h), _mapply(M, x, y + h),
               _mapply(M, x, y)]
        self.cur = pts
        self.path.append(pts)
        self.kind_hint[id(pts)] = "rect"

    def _paint(self, o: bytes) -> None:
        stroke = o in (b"S", b"s", b"B", b"B*", b"b", b"b*")
        fill = o in (b"f", b"F", b"f*", b"B", b"B*", b"b", b"b*")
        page = self.page
        for pts in self.path:
            if len(pts) < 2:
                continue
            kind = self.kind_hint.get(id(pts), "curve")
            if kind == "line" and len(pts) == 2:
                dx0, dy0 = page.to_display(pts[0][0], pts[0][1])
                dx1, dy1 = page.to_display(pts[1][0], pts[1][1])
                x0, y0, x1, y1 = dx0, dy0, dx1, dy1
            else:
                xs = [p[0] for p in pts]
                ys = [p[1] for p in pts]
                ax0, ay0 = page.to_display(min(xs), min(ys))
                ax1, ay1 = page.to_display(max(xs), max(ys))
                x0, y0 = min(ax0, ax1), min(ay0, ay1)
                x1, y1 = max(ax0, ax1), max(ay0, ay1)
                if kind != "rect":
                    if _is_axis_rect(pts):
                        kind = "rect"
                    elif _is_collinear(pts):
                        kind = "line"
                    else:
                        kind = "curve"
                else:
                    kind = "rect"
            page.drawings.append({
                "kind": kind,
                "x0": float(x0), "y0": float(y0),
                "x1": float(x1), "y1": float(y1),
                "stroke": bool(stroke), "fill": bool(fill),
                "line_width": float(self.lw),
                "seq": page.next_seq(),
            })
        self.path = []
        self.cur = None
        self.kind_hint = {}

    # -- XObjects ---------------------------------------------------------
    def _do(self, name: str) -> None:
        obj, ref = self._xobject(name)
        if not isinstance(obj, Stream):
            return
        sub = str(obj.d.get("Subtype") or "")
        page = self.page
        if sub == "Image":
            _emit_image(page, obj, self.ctm)
            return
        if sub == "Form":
            if self.depth >= 6:
                return
            mtx = obj.d.get("Matrix")
            m = _nums6(mtx) if isinstance(mtx, list) and len(mtx) >= 6 else \
                (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
            newctm = _mmul(m, self.ctm)
            res = obj.d.get("Resources")
            res = page.doc.get(res) if res is not None else self.res
            data = obj.data()
            if data:
                child = _Interp(page, res, newctm, self.depth + 1)
                try:
                    child.run(data)
                except _InlineImage:
                    pass
                except Exception:
                    pass


class _InlineImage(Exception):
    pass


def _is_axis_rect(pts: list) -> bool:
    if len(pts) < 4:
        return False
    xs = {round(p[0], 2) for p in pts}
    ys = {round(p[1], 2) for p in pts}
    return len(xs) == 2 and len(ys) == 2


def _is_collinear(pts: list) -> bool:
    if len(pts) < 2:
        return False
    x0, y0 = pts[0]
    x1, y1 = pts[-1]
    dx, dy = x1 - x0, y1 - y0
    if abs(dx) < 1e-9 and abs(dy) < 1e-9:
        return False
    for x, y in pts[1:-1]:
        if abs((x - x0) * dy - (y - y0) * dx) > 1e-6 * (abs(dx) + abs(dy) + 1.0):
            return False
    return True


def _emit_image(page: "Page", obj: Stream, ctm) -> None:
    d = obj.d
    filt = d.get("Filter")
    if isinstance(filt, list) and filt:
        fname = str(filt[0])
    elif filt is not None:
        fname = str(filt)
    else:
        fname = ""
    _emit_image_dict(page, d, ctm, fname)


def _emit_image_dict(page: "Page", d: dict, ctm, fname: str = "") -> None:
    M = ctm
    corners = [_mapply(M, 0.0, 0.0), _mapply(M, 1.0, 0.0),
               _mapply(M, 1.0, 1.0), _mapply(M, 0.0, 1.0)]
    xs = [p[0] for p in corners]
    ys = [p[1] for p in corners]
    a0, b0 = page.to_display(min(xs), min(ys))
    a1, b1 = page.to_display(max(xs), max(ys))
    w = None
    h = None
    try:
        if d.get("Width") is not None:
            w = int(page.doc.get(d.get("Width")))
        if d.get("Height") is not None:
            h = int(page.doc.get(d.get("Height")))
    except Exception:
        pass
    page.images.append({
        "x0": min(a0, a1), "y0": min(b0, b1),
        "x1": max(a0, a1), "y1": max(b0, b1),
        "width": w, "height": h, "filter": fname,
    })
    page._image_area += abs((a1 - a0) * (b1 - b0))


def _nums6(a: list) -> tuple:
    vals = [_f(x) for x in a[:6]]
    while len(vals) < 6:
        vals.append(0.0)
    return (vals[0], vals[1], vals[2], vals[3], vals[4], vals[5])


def _f(v: Any, default: float = 0.0) -> float:
    if isinstance(v, bool):
        return default
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, (str, Name)):
        return default
    if isinstance(v, Ref):
        return default
    return default


# --------------------------------------------------------------------------
# page
# --------------------------------------------------------------------------

class Page:
    """One PDF page with runs / drawings / images in a top-left frame."""

    def __init__(self, doc: "Document", index: int, ref, pdict: dict,
                 inherited: dict) -> None:
        self.doc = doc
        self.index = index
        self.ref = ref
        self.dict = pdict
        self.warnings: List[str] = []
        self.runs: List[dict] = []
        self.drawings: List[dict] = []
        self.images: List[dict] = []
        self._seq = 0
        self._text: Optional[str] = None
        self._image_area = 0.0

        box = self._box_from(pdict, inherited)
        self.box = box
        llx, lly, urx, ury = box
        w = max(1.0, urx - llx)
        h = max(1.0, ury - lly)
        rot = doc.get(pdict.get("Rotate", inherited.get("Rotate", 0)))
        try:
            rot = float(rot)
        except Exception:
            rot = 0.0
        rot = int(round(rot / 90.0)) % 4 * 90
        self.rotation = float(rot)
        if rot in (90, 270):
            self.width, self.height = h, w
        else:
            self.width, self.height = w, h

        self.mediabox = (llx, lly, urx, ury)
        self.cropbox = self._box_from(
            {"MediaBox": pdict.get("CropBox", inherited.get("CropBox"))}, {}) \
            if (pdict.get("CropBox") or inherited.get("CropBox")) else box

        self.resources = self._resources(pdict, inherited)
        if not doc.needs_pass:
            try:
                self._interpret(pdict, inherited)
            except _InlineImage:
                pass
            except Exception as exc:
                self.warnings.append("content stream error: %s" % (exc,))
        else:
            self.warnings.append(
                "content not decoded: file is encrypted and the password is unknown")

    # -- geometry ---------------------------------------------------------
    def _box_from(self, pdict: dict, inherited: dict) -> tuple:
        doc = self.doc
        raw = pdict.get("MediaBox")
        if raw is None:
            raw = inherited.get("MediaBox")
        box = doc.get(raw)
        if not isinstance(box, list) or len(box) < 4:
            return (0.0, 0.0, 612.0, 792.0)
        try:
            vals = [float(doc.get(v) or 0) for v in box[:4]]
        except Exception:
            return (0.0, 0.0, 612.0, 792.0)
        x0, y0, x1, y1 = vals
        if x1 < x0:
            x0, x1 = x1, x0
        if y1 < y0:
            y0, y1 = y1, y0
        if x1 - x0 < 1 or y1 - y0 < 1:
            return (0.0, 0.0, 612.0, 792.0)
        return (x0, y0, x1, y1)

    def _resources(self, pdict: dict, inherited: dict) -> dict:
        res = pdict.get("Resources")
        if res is None:
            res = inherited.get("Resources")
        obj = self.doc.get(res)
        if isinstance(obj, dict):
            return obj
        return {}

    def to_display(self, x: float, y: float) -> Tuple[float, float]:
        llx, lly, urx, ury = self.box
        r = self.rotation
        if r == 90:
            return (y - lly, x - llx)
        if r == 180:
            return (urx - x, y - lly)
        if r == 270:
            return (ury - y, urx - x)
        return (x - llx, ury - y)

    def next_seq(self) -> int:
        self._seq += 1
        return self._seq

    # -- content ----------------------------------------------------------
    def _contents_data(self) -> bytes:
        doc = self.doc
        c = doc.get(self.dict.get("Contents"))
        if c is None:
            return b""
        parts: List[bytes] = []
        if isinstance(c, Stream):
            parts.append(c.data() or b"")
        elif isinstance(c, list):
            for item in c:
                obj = doc.get(item)
                if isinstance(obj, Stream):
                    parts.append(obj.data() or b"")
                elif isinstance(obj, list):
                    for sub in obj:
                        s2 = doc.get(sub)
                        if isinstance(s2, Stream):
                            parts.append(s2.data() or b"")
        if not parts:
            return b""
        return b"\n".join(parts)

    def _interpret(self, pdict: dict, inherited: dict) -> None:
        data = self._contents_data()
        if not data:
            return
        it = _Interp(self, self.resources, (1.0, 0.0, 0.0, 1.0, 0.0, 0.0))
        try:
            it.run(data)
        except _InlineImage:
            pass
        except Exception as exc:
            self.warnings.append("content interpretation: %s" % (exc,))

    # -- text -------------------------------------------------------------
    @property
    def text_layer_chars(self) -> int:
        txt = self.extract_text()
        return sum(1 for ch in txt if not ch.isspace())

    @property
    def image_area_ratio(self) -> float:
        area = self.width * self.height
        if area <= 0:
            return 0.0
        return max(0.0, min(1.0, self._image_area / area))

    def _rows(self, runs: List[dict]) -> List[List[dict]]:
        """Cluster runs into visual lines (superscripts follow their base line)."""
        if not runs:
            return []
        hs = sorted(r["y1"] - r["y0"] for r in runs)
        med_h = hs[len(hs) // 2] if hs else 10.0
        sizes: Dict[int, int] = {}
        for r in runs:
            k = int(round(r["size"]))
            sizes[k] = sizes.get(k, 0) + 1
        body_size = max(sizes, key=lambda s: (sizes[s], s)) if sizes else 10
        body = [r for r in runs if r["size"] >= 0.8 * body_size]
        small = [r for r in runs if r["size"] < 0.8 * body_size]
        tol = max(1.6, 0.30 * med_h)
        lines: List[list] = []          # [center_y, runs]
        for r in sorted(body, key=lambda r: (r["y1"] + r["y0"]) / 2.0):
            yc = (r["y1"] + r["y0"]) / 2.0
            best = None
            for L in lines:
                d = abs(yc - L[0])
                if d <= tol and (best is None or d < best[0]):
                    best = (d, L)
            if best is None:
                lines.append([yc, [r]])
            else:
                L = best[1]
                n = len(L[1])
                L[0] = (L[0] * n + yc) / (n + 1)
                L[1].append(r)
        centres = sorted(L[0] for L in lines)
        gaps = [b - a for a, b in zip(centres, centres[1:]) if b - a > 0.5]
        if gaps:
            gaps.sort()
            spacing = gaps[len(gaps) // 2]
        else:
            spacing = med_h * 1.2
        reach = max(2.0, 0.9 * spacing)
        for r in small:
            yc = (r["y1"] + r["y0"]) / 2.0
            best = None
            for L in lines:
                d = abs(yc - L[0])
                if d <= reach and (best is None or d < best[0]):
                    best = (d, L)
            if best is None:
                lines.append([yc, [r]])
            else:
                best[1][1].append(r)
        lines.sort(key=lambda L: L[0])
        out: List[List[dict]] = []
        for _yc, row in lines:
            row.sort(key=lambda r: r["x0"])
            out.append(row)
        return out

    def _gutter(self, runs: List[dict]) -> Optional[float]:
        """Detect a single vertical gutter for a group of runs."""
        W = self.width
        if W <= 0 or len(runs) < 8:
            return None
        narrow = [r for r in runs if (r["x1"] - r["x0"]) < 0.55 * W]
        if len(narrow) < 8:
            return None
        step = max(1.0, W / 400.0)
        nb = int(W / step) + 2
        diff = [0] * (nb + 2)
        for r in narrow:
            a = int(max(0.0, r["x0"]) / step)
            b = int(min(W, r["x1"]) / step) + 1
            if b <= a:
                b = a + 1
            diff[min(a, nb)] += 1
            diff[min(b, nb)] -= 1
        cov = [0] * nb
        c = 0
        for i in range(nb):
            c += diff[i]
            cov[i] = c
        lim = max(1.0, 0.015 * len(narrow))
        best = None
        i = 0
        while i < nb:
            if cov[i] <= lim:
                j = i
                while j < nb and cov[j] <= lim:
                    j += 1
                wdt = (j - i) * step
                center = (i + j) / 2.0 * step
                if wdt >= 0.025 * W and 0.12 * W < center < 0.88 * W:
                    left = [r for r in narrow if r["x1"] <= center]
                    right = [r for r in narrow if r["x0"] >= center]
                    nl, nr = len(left), len(right)
                    # a real text gutter carries a comparable amount of text on
                    # both sides; a table's inter-column gap does not
                    if nl < 0.18 * len(narrow) or nr < 0.18 * len(narrow):
                        i = j
                        continue
                    if min(nl, nr) < 0.30 * max(nl, nr):
                        i = j
                        continue
                    # ... and it runs down most of the page, unlike a gap that
                    # only exists inside a compact table or figure block
                    lext = (max(r["y1"] for r in left) -
                            min(r["y0"] for r in left)) if left else 0.0
                    rext = (max(r["y1"] for r in right) -
                            min(r["y0"] for r in right)) if right else 0.0
                    if min(lext, rext) < 0.30 * self.height:
                        i = j
                        continue
                    score = (wdt, -abs(center - 0.5 * W))
                    if best is None or score > best[0]:
                        best = (score, center)
                i = j
            else:
                i += 1
        return best[1] if best else None

    def _order(self, runs: List[dict]) -> List[List[dict]]:
        """Return rows in reading order (column aware when a gutter exists)."""
        if not runs:
            return []
        W = max(1.0, self.width)
        g = self._gutter(runs)
        if g is None:
            return self._rows(runs)
        left = [r for r in runs if r["x1"] <= g]
        right = [r for r in runs if r["x0"] >= g]
        cross = [r for r in runs if r["x0"] < g < r["x1"]]
        events: List[tuple] = []
        for side, group in ((0, left), (1, right), (2, cross)):
            for row in self._rows(group):
                events.append((row[0]["y0"], side, row))
        events.sort(key=lambda t: (t[0], t[1]))
        out: List[List[dict]] = []
        band: List[tuple] = []

        def flush() -> None:
            if band:
                band.sort(key=lambda t: (t[1], t[0]))
                out.extend(t[2] for t in band)
                del band[:]

        for y0, side, row in events:
            if side == 2:
                flush()
                out.append(row)
            else:
                band.append((y0, side, row))
        flush()
        return out

    def extract_text(self) -> str:
        if self._text is not None:
            return self._text
        rows = self._order(self.runs)
        lines: List[str] = []
        for row in rows:
            parts: List[str] = []
            prev = None
            for r in row:
                txt = r["text"]
                if not txt:
                    continue
                if prev is not None:
                    gap = r["x0"] - prev["x1"]
                    thr = 0.22 * max(3.0, min(r["size"], prev["size"]))
                    if gap > thr and parts and not parts[-1].endswith(" ") \
                            and not txt.startswith(" "):
                        parts.append(" ")
                parts.append(txt)
                prev = r
            line = "".join(parts).strip()
            if line:
                lines.append(line)
        self._text = "\n".join(lines)
        return self._text

    def __repr__(self) -> str:  # pragma: no cover - debugging helper
        return "<Page %d %.1fx%.1f runs=%d>" % (
            self.index, self.width, self.height, len(self.runs))


# --------------------------------------------------------------------------
# document
# --------------------------------------------------------------------------

_XREF_LINE = re.compile(rb"(\d{1,10})\s+(\d{1,5})\s+([nf])")
_OBJ_RE = re.compile(rb"(?<![0-9])(\d{1,10})\s+(\d{1,5})\s+obj\b")


class Document:
    """Parsed PDF document."""

    def __init__(self, path) -> None:
        p = Path(path)
        if not p.exists():
            raise MinipdfError("file not found: %s" % (path,))
        try:
            self._buf = p.read_bytes()
        except Exception as exc:
            raise MinipdfError("cannot read %s: %s" % (path, exc))
        self.path = str(p)
        self.warnings: List[str] = []
        self.metadata: Dict[str, Any] = {}
        self.encrypted = False
        self.needs_pass = False
        self.page_count = 0
        self._cache: Dict[Tuple[int, int], Any] = {}
        self._objstm: Dict[int, Dict[int, Any]] = {}
        self._fonts: Dict[int, FontInfo] = {}
        self._xref: Dict[int, tuple] = {}
        self._brute_map: Optional[Dict[int, int]] = None
        self._trailer: Dict[str, Any] = {}
        self._crypt: Optional[_StdSecurity] = None
        self._page_refs: List[tuple] = []
        self._pages: Dict[int, Page] = {}
        self.trailer = self._trailer
        self._content_cache: Dict[int, bytes] = {}

        if not self._buf.startswith(b"%PDF-") and b"%PDF-" not in self._buf[:1024]:
            self.warnings.append("missing %PDF- header")
        self._load()
        if not self._buf:
            raise MinipdfError("empty file")

    # -- public -----------------------------------------------------------
    def page(self, index: int) -> Page:
        n = len(self._page_refs)
        if index < 0:
            index += n
        if index < 0 or index >= n:
            raise MinipdfError("page index %r out of range (0..%d)" % (index, n - 1))
        pg = self._pages.get(index)
        if pg is None:
            ref, pdict, inherited = self._page_refs[index]
            pg = Page(self, index, ref, pdict, inherited)
            self._pages[index] = pg
        return pg

    def close(self) -> None:
        self._pages.clear()
        self._cache.clear()
        self._objstm.clear()
        self._fonts.clear()
        self._content_cache.clear()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False

    def __len__(self) -> int:
        return self.page_count

    # -- object access ----------------------------------------------------
    def get(self, obj: Any) -> Any:
        guard = 0
        while isinstance(obj, Ref):
            obj = self._resolve(obj)
            guard += 1
            if guard > 64:
                return None
        return obj

    def font_info(self, d: dict) -> FontInfo:
        key = id(d)
        fi = self._fonts.get(key)
        if fi is None:
            fi = FontInfo(d, self)
            self._fonts[key] = fi
        return fi

    def _resolve(self, ref: Ref) -> Any:
        key = (ref.num, ref.gen)
        if key in self._cache:
            return self._cache[key]
        self._cache[key] = None  # cycle guard
        try:
            val = self._load_object(ref.num, ref.gen)
        except Exception:
            val = None
        self._cache[key] = val
        return val

    def _load_object(self, num: int, gen: int) -> Any:
        ent = self._xref.get(num)
        if ent is not None:
            if ent[0] == "n":
                obj = self._parse_indirect_at(ent[1], num)
                if obj is not None:
                    return obj
            elif ent[0] == "c":
                table = self._load_objstm(ent[1])
                if num in table:
                    return table[num]
        off = self._brute().get(num)
        if off is not None:
            return self._parse_indirect_at(off, num)
        return None

    def _parse_indirect_at(self, off: int, expect: Optional[int] = None) -> Any:
        buf = self._buf
        if not (0 <= off < len(buf)):
            return None
        lx = Lexer(buf, off)
        try:
            num = lx.parse()
            gen = lx.parse()
            kw = lx.parse()
        except MinipdfError:
            return None
        if not isinstance(num, int) or not isinstance(gen, int):
            return None
        if not isinstance(kw, Keyword) or kw.value != b"obj":
            return None
        if expect is not None and num != expect:
            return None
        try:
            obj = lx.parse()
        except MinipdfError:
            return None
        lx.skip_ws()
        if self._buf[lx.pos:lx.pos + 6] == b"stream":
            lx.pos += 6
            raw = self._read_stream(lx, obj if isinstance(obj, dict) else {})
            posted = self._post(obj, num, gen)
            return Stream(posted if isinstance(posted, dict) else {},
                          raw, self, num, gen)
        return self._post(obj, num, gen)

    def _read_stream(self, lx: Lexer, d: dict) -> bytes:
        buf = self._buf
        n = len(buf)
        i = lx.pos
        if buf[i:i + 2] == b"\r\n":
            i += 2
        elif buf[i:i + 1] in (b"\n", b"\r"):
            i += 1
        start = i
        length = None
        raw_len = d.get("Length") if isinstance(d, dict) else None
        if isinstance(raw_len, (int, float)):
            length = int(raw_len)
        elif isinstance(raw_len, Ref):
            val = self.get(raw_len)
            if isinstance(val, (int, float)):
                length = int(val)
        if length is not None and 0 <= length <= n - start:
            end = start + length
            tail = buf[end:end + 24].lstrip()
            if tail.startswith(b"endstream"):
                lx.pos = end
                return buf[start:end]
        idx = buf.find(b"endstream", start)
        if idx < 0:
            idx = n
        raw = buf[start:idx]
        if raw.endswith(b"\r\n"):
            raw = raw[:-2]
        elif raw.endswith(b"\n") or raw.endswith(b"\r"):
            raw = raw[:-1]
        lx.pos = idx
        return raw

    def _post(self, obj: Any, num: int, gen: int) -> Any:
        cry = self._crypt
        if isinstance(obj, bytes):
            if cry is not None and cry.ok:
                return cry.decrypt_string(obj, num, gen)
            return obj
        if isinstance(obj, list):
            return [self._post(v, num, gen) for v in obj]
        if isinstance(obj, dict):
            return {k: self._post(v, num, gen) for k, v in obj.items()}
        if isinstance(obj, Stream):
            obj.d = {k: self._post(v, num, gen) for k, v in obj.d.items()}
            return obj
        return obj

    def _load_objstm(self, num: int) -> Dict[int, Any]:
        if num in self._objstm:
            return self._objstm[num]
        self._objstm[num] = {}
        stm = self._resolve(Ref(num, 0))
        if not isinstance(stm, Stream):
            return {}
        data = stm.data()
        if not data:
            return {}
        try:
            count = int(self.get(stm.d.get("N")) or 0)
            first = int(self.get(stm.d.get("First")) or 0)
        except Exception:
            return {}
        head = data[:first]
        pairs = [(int(a), int(b)) for a, b in
                 re.findall(rb"(\d+)\s+(\d+)", head)]
        table: Dict[int, Any] = {}
        for onum, ooff in pairs[:max(0, count)]:
            try:
                lx = Lexer(data, first + ooff)
                val = lx.parse()
            except Exception:
                continue
            table[onum] = self._post(val, num, 0)
        self._objstm[num] = table
        return table

    def _brute(self) -> Dict[int, int]:
        if self._brute_map is None:
            m: Dict[int, int] = {}
            for mm in _OBJ_RE.finditer(self._buf):
                num = int(mm.group(1))
                if num not in m:
                    m[num] = mm.start()
            self._brute_map = m
        return self._brute_map

    # -- xref -------------------------------------------------------------
    def _startxref(self) -> Optional[int]:
        i = self._buf.rfind(b"startxref")
        if i < 0:
            return None
        m = re.match(rb"startxref\s+(\d+)", self._buf[i:])
        if not m:
            return None
        try:
            return int(m.group(1))
        except Exception:
            return None

    def _load(self) -> None:
        self._load_xref()
        self._merge_trailer_guards()
        self._setup_encryption()
        self._build_pages()
        self._build_metadata()
        if self.page_count == 0:
            if not self._xref and not self._brute():
                raise MinipdfError(
                    "no PDF objects found in %s (not a PDF file?)" % self.path)
            self.warnings.append("no pages found in page tree")

    def _merge_trailer_guards(self) -> None:
        if not self._xref:
            self.warnings.append(
                "no usable cross-reference table; using brute-force object scan")

    def _load_xref(self) -> None:
        buf = self._buf
        sx = self._startxref()
        queue: List[int] = []
        if sx is not None:
            queue.append(sx)
        else:
            self.warnings.append("startxref not found; scanning for objects")
        seen = set()
        guard = 0
        found = False
        while queue and guard < 96:
            guard += 1
            off = queue.pop(0)
            if off in seen or not (0 <= off < len(buf)):
                continue
            seen.add(off)
            lx = Lexer(buf, off)
            lx.skip_ws()
            if buf[lx.pos:lx.pos + 4] == b"xref":
                try:
                    entries, tr = self._xref_table(lx)
                except Exception as exc:
                    self.warnings.append("xref table at %d unreadable: %s" % (off, exc))
                    continue
                for k, v in entries.items():
                    self._xref.setdefault(k, v)
                found = found or bool(entries)
                self._merge_trailer(tr)
                for key in ("XRefStm", "Prev"):
                    val = tr.get(key)
                    if isinstance(val, int):
                        queue.append(val)
            else:
                stm = self._parse_indirect_at(off)
                if isinstance(stm, Stream) and str(stm.d.get("Type", "")) == "XRef":
                    try:
                        entries, tr = self._xref_stream(stm)
                    except Exception as exc:
                        self.warnings.append(
                            "xref stream at %d unreadable: %s" % (off, exc))
                        continue
                    for k, v in entries.items():
                        self._xref.setdefault(k, v)
                    found = found or bool(entries)
                    self._merge_trailer(tr)
                    prev = tr.get("Prev")
                    if isinstance(prev, int):
                        queue.append(prev)
                else:
                    continue
        if not found:
            self.warnings.append("cross-reference data unusable; brute-force scan")

    def _merge_trailer(self, tr: dict) -> None:
        if not isinstance(tr, dict):
            return
        for k, v in tr.items():
            if k in ("Prev", "XRefStm", "Size"):
                continue
            self._trailer.setdefault(k, v)

    def _xref_table(self, lx: Lexer) -> Tuple[Dict[int, tuple], dict]:
        buf = self._buf
        n = len(buf)
        entries: Dict[int, tuple] = {}
        lx.pos += 4  # 'xref'
        while True:
            lx.skip_ws()
            if buf[lx.pos:lx.pos + 7] == b"trailer":
                lx.pos += 7
                tr = lx.parse()
                return entries, (tr if isinstance(tr, dict) else {})
            start = lx.pos
            try:
                first = lx.parse()
                count = lx.parse()
            except MinipdfError:
                return entries, {}
            if not isinstance(first, int) or not isinstance(count, int):
                lx.pos = start
                return entries, {}
            if count < 0 or count > 5_000_000:
                return entries, {}
            for i in range(count):
                lx.skip_ws()
                m = _XREF_LINE.match(buf, lx.pos)
                if not m:
                    break
                num = first + i
                if num not in entries:
                    if m.group(3) == b"n":
                        entries[num] = ("n", int(m.group(1)))
                    else:
                        entries[num] = ("f", 0)
                lx.pos = m.end()
                while lx.pos < n and buf[lx.pos] not in b"\r\n":
                    lx.pos += 1
            if lx.pos >= n:
                return entries, {}

    def _xref_stream(self, stm: Stream) -> Tuple[Dict[int, tuple], dict]:
        d = stm.d
        w = self.get(d.get("W"))
        if not isinstance(w, list) or len(w) < 3:
            raise MinipdfError("bad /W in xref stream")
        try:
            widths = [int(self.get(x) or 0) for x in w[:3]]
        except Exception:
            raise MinipdfError("bad /W in xref stream")
        size = self.get(d.get("Size"))
        try:
            size = int(size or 0)
        except Exception:
            size = 0
        index = self.get(d.get("Index"))
        pairs: List[Tuple[int, int]]
        if isinstance(index, list) and len(index) >= 2:
            vals = []
            for x in index:
                try:
                    vals.append(int(self.get(x) or 0))
                except Exception:
                    vals.append(0)
            pairs = [(vals[i], vals[i + 1]) for i in range(0, len(vals) - 1, 2)]
        else:
            pairs = [(0, size)]
        data = stm.data()
        rowlen = sum(widths)
        if rowlen <= 0:
            raise MinipdfError("zero-width xref rows")
        entries: Dict[int, tuple] = {}
        pos = 0
        total = len(data)
        for start, count in pairs:
            for i in range(max(0, count)):
                if pos + rowlen > total:
                    break
                fields = []
                p = pos
                for wd in widths:
                    if wd == 0:
                        fields.append(None)
                    else:
                        fields.append(int.from_bytes(data[p:p + wd], "big"))
                        p += wd
                pos += rowlen
                typ = fields[0] if fields[0] is not None else 1
                f2 = fields[1] or 0
                f3 = fields[2] or 0
                num = start + i
                if num in entries:
                    continue
                if typ == 1:
                    entries[num] = ("n", f2)
                elif typ == 2:
                    entries[num] = ("c", f3)
                else:
                    entries[num] = ("f", 0)
        return entries, d

    # -- encryption -------------------------------------------------------
    def _setup_encryption(self) -> None:
        enc = self._trailer.get("Encrypt")
        if enc is None:
            return
        self.encrypted = True
        ed = self.get(enc)
        if not isinstance(ed, dict):
            self.needs_pass = True
            self.warnings.append("unreadable /Encrypt dictionary")
            return
        try:
            sec = _StdSecurity(self, ed)
        except Exception as exc:
            self.needs_pass = True
            self.warnings.append("encryption handler failed: %s" % (exc,))
            return
        if sec.ok:
            self._crypt = sec
        else:
            self.needs_pass = True
            self.warnings.append("encrypted: %s" % (sec.reason,))

    # -- page tree --------------------------------------------------------
    def _build_pages(self) -> None:
        cat = None
        root = self._trailer.get("Root")
        if root is not None:
            obj = self.get(root)
            if isinstance(obj, dict):
                cat = obj
        if cat is None:
            cat = self._find_type("Catalog")
            if cat is not None:
                self.warnings.append("catalog located by brute-force scan")
        refs: List[tuple] = []
        pages_ref = cat.get("Pages") if isinstance(cat, dict) else None
        if pages_ref is not None:
            self._walk_pages(pages_ref, {}, refs, set(), 0)
        if not refs:
            # last resort: every /Type /Page object in file order
            for num in sorted(self._brute()):
                obj = self._resolve(Ref(num, 0))
                if isinstance(obj, dict) and str(obj.get("Type", "")) == "Page":
                    refs.append((Ref(num, 0), obj, {}))
            if refs:
                self.warnings.append("page tree unusable; pages found by scan")
        self._page_refs = refs
        self.page_count = len(refs)

    def _walk_pages(self, ref, inherited: dict, out: list, seen: set,
                    depth: int) -> None:
        if depth > 64:
            return
        rnum = ref.num if isinstance(ref, Ref) else None
        if rnum is not None:
            if rnum in seen:
                return
            seen.add(rnum)
        node = self.get(ref)
        if not isinstance(node, dict):
            return
        typ = str(node.get("Type", ""))
        kids = self.get(node.get("Kids"))
        if typ == "Page" or (kids is None and typ != "Pages"):
            out.append((ref, node, dict(inherited)))
            return
        if not isinstance(kids, list):
            if kids is None:
                return
            kids = [kids]
        inh = dict(inherited)
        for k in ("MediaBox", "CropBox", "Rotate", "Resources"):
            v = node.get(k)
            if v is not None:
                inh[k] = v
        for kid in kids:
            self._walk_pages(kid, inh, out, seen, depth + 1)

    def _find_type(self, typename: str):
        for num in sorted(self._brute()):
            obj = self._resolve(Ref(num, 0))
            if isinstance(obj, dict) and str(obj.get("Type", "")) == typename:
                return obj
        return None

    # -- metadata ---------------------------------------------------------
    def _build_metadata(self) -> None:
        if self.needs_pass:
            self.metadata = {}
            self.warnings.append("metadata not decoded (encrypted)")
            return
        info = self.get(self._trailer.get("Info"))
        if not isinstance(info, dict):
            return
        for key in ("Title", "Author", "Subject", "Keywords", "Creator",
                    "Producer", "CreationDate", "ModDate"):
            val = self.get(info.get(key))
            if isinstance(val, bytes):
                txt = _decode_text_string(val)
                if txt:
                    self.metadata[key] = txt
            elif isinstance(val, (str, Name)):
                self.metadata[key] = str(val)


def _decode_text_string(raw: bytes) -> str:
    if not raw:
        return ""
    if raw[:2] in (b"\xfe\xff",):
        try:
            return raw[2:].decode("utf-16-be", "replace")
        except Exception:
            pass
    if raw[:2] == b"\xff\xfe":
        try:
            return raw[2:].decode("utf-16-le", "replace")
        except Exception:
            pass
    try:
        return raw.decode("utf-8")
    except Exception:
        pass
    try:
        return raw.decode("cp1252")
    except Exception:
        return raw.decode("latin-1", "replace")


# --------------------------------------------------------------------------
# public entry points
# --------------------------------------------------------------------------

def probe() -> dict:
    """Report backend availability (always available: pure stdlib)."""
    return {
        "available": True,
        "version": __version__,
        "reason": "pure Python standard library, no third-party dependencies",
        "python": "stdlib",
    }


def open_pdf(path) -> Document:
    """Open a PDF file.  Raises :class:`MinipdfError` only if nothing opens."""
    return Document(path)


def quick_text(path) -> List[str]:
    """Return one plain-text string per page."""
    doc = open_pdf(path)
    try:
        out = []
        for i in range(doc.page_count):
            try:
                out.append(doc.page(i).extract_text())
            except Exception:
                out.append("")
        return out
    finally:
        doc.close()

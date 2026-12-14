#!/usr/bin/env python3
"""protodump: дістає вшиті protobuf-дескриптори (FileDescriptorProto) з бінарника.

Go, C++ та інші реалізації protobuf зберігають опис .proto-файлів у бінарнику
нестисненим. Скрипт знаходить їх за іменем файлу, розбирає і друкує повідомлення,
поля (з JSON-іменами), enum-и та сервіси з методами. Файл лише читається.

    python protodump.py <бінарник> <папка_виводу> [regex_по_імені_proto]

Приклад:
    python protodump.py language_server.exe out "language_server_pb|cortex_pb"
    grep -n "rpc " out/*language_server*.txt          # усі методи сервісу
    awk '/^message StartCascadeRequest \\{/,/^}/' out/*language_server*.txt

Лише стандартна бібліотека. Запускай з прапорцем -I, якщо бінарник із ненадійного джерела.
"""
import mmap
import os
import re
import sys

TYPES = {1: "double", 2: "float", 3: "int64", 4: "uint64", 5: "int32", 6: "fixed64",
         7: "fixed32", 8: "bool", 9: "string", 10: "group", 11: "message", 12: "bytes",
         13: "uint32", 14: "enum", 15: "sfixed32", 16: "sfixed64", 17: "sint32", 18: "sint64"}
FILE_FIELDS = {1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 14}
NAME_RE = re.compile(rb"\x0a([\x05-\x7f])([A-Za-z0-9_][A-Za-z0-9_/.\-]{2,125}\.proto)")


def varint(b, i):
    r = s = 0
    while True:
        if i >= len(b):
            raise ValueError("eof")
        c = b[i]
        i += 1
        r |= (c & 0x7F) << s
        if not c & 0x80:
            return r, i
        s += 7
        if s > 63:
            raise ValueError("varint")


def fields(b):
    i, out = 0, []
    while i < len(b):
        tag, j = varint(b, i)
        fn, wt = tag >> 3, tag & 7
        if fn == 0:
            raise ValueError("field 0")
        if wt == 0:
            v, j = varint(b, j)
        elif wt == 2:
            n, j = varint(b, j)
            if j + n > len(b):
                raise ValueError("length")
            v = b[j:j + n]
            j += n
        elif wt == 1:
            v = b[j:j + 8]
            j += 8
        elif wt == 5:
            v = b[j:j + 4]
            j += 4
        else:
            raise ValueError("wire type")
        out.append((fn, wt, v))
        i = j
    return out


def parse_file(buf, start, maxlen=8_000_000):
    """Читає поля FileDescriptorProto від start, доки вони схожі на правду."""
    i, end, out = start, min(len(buf), start + maxlen), []
    while i < end:
        try:
            tag, j = varint(buf, i)
        except ValueError:
            break
        fn, wt = tag >> 3, tag & 7
        if fn not in FILE_FIELDS:
            break
        if wt == 2:
            try:
                n, j = varint(buf, j)
            except ValueError:
                break
            if j + n > end:
                break
            v = bytes(buf[j:j + n])
            j += n
            if fn in (4, 5, 6):
                try:
                    fields(v)
                except Exception:
                    break
        elif wt == 0:
            try:
                v, j = varint(buf, j)
            except ValueError:
                break
        else:
            break
        out.append((fn, wt, v))
        i = j
    return out, i


def dump_enum(b, indent, lines):
    f = fields(b)
    name = next(v.decode() for fn, _, v in f if fn == 1)
    vals = []
    for fn, _, v in f:
        if fn == 2:
            d = {k: x for k, _, x in fields(v)}
            vals.append(f"{d[1].decode()}={d.get(2, 0)}")
    lines.append(f"{indent}enum {name} {{ " + "; ".join(vals) + " }")


def dump_message(b, indent, lines):
    f = fields(b)
    name = next(v.decode() for fn, _, v in f if fn == 1)
    oneofs = [fields(v)[0][2].decode() for fn, _, v in f if fn == 8]
    lines.append(f"{indent}message {name} {{")
    for fn, _, v in f:
        if fn == 2:
            d = {k: x for k, _, x in fields(v)}
            t = d[6].decode().lstrip(".") if d.get(6) else TYPES.get(d.get(5), "?")
            rep = "repeated " if d.get(4) == 3 else ""
            oo = ""
            if 9 in d and d[9] < len(oneofs) and not d.get(17):
                oo = f"  // oneof {oneofs[d[9]]}"
            lines.append(f"{indent}  {rep}{t} {d[1].decode()} = {d[3]};  // json: {d.get(10, b'').decode()}{oo}")
        elif fn == 3:
            dump_message(v, indent + "  ", lines)
        elif fn == 4:
            dump_enum(v, indent + "  ", lines)
    lines.append(f"{indent}}}")


def dump_service(b, lines):
    f = fields(b)
    name = next(v.decode() for fn, _, v in f if fn == 1)
    lines.append(f"service {name} {{")
    for fn, _, v in f:
        if fn == 2:
            d = {k: x for k, _, x in fields(v)}
            cs = "stream " if d.get(5) else ""
            ss = "stream " if d.get(6) else ""
            lines.append(f"  rpc {d[1].decode()}({cs}{d[2].decode().lstrip('.')}) "
                         f"returns ({ss}{d[3].decode().lstrip('.')});")
    lines.append("}")


def main():
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if len(sys.argv) < 3:
        sys.exit(__doc__)
    path, outdir = sys.argv[1], sys.argv[2]
    want = re.compile(sys.argv[3]) if len(sys.argv) > 3 else None
    os.makedirs(outdir, exist_ok=True)
    best = {}
    with open(path, "rb") as fh:
        buf = mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ)
        for m in NAME_RE.finditer(buf):
            if m.group(1)[0] != len(m.group(2)):
                continue
            name = m.group(2).decode()
            if want and not want.search(name):
                continue
            parsed, end = parse_file(buf, m.start())
            defs = sum(1 for fn, _, _ in parsed if fn in (4, 5, 6))
            size = end - m.start()
            if defs == 0 or best.get(name, 0) >= size:
                continue
            best[name] = size
            pkg = next((v.decode() for fn, _, v in parsed if fn == 2), "")
            lines = [f"// {name}  package {pkg}  ({size} bytes)"]
            for fn, _, v in parsed:
                try:
                    if fn == 3:
                        lines.append(f'import "{v.decode()}";')
                    elif fn == 4:
                        dump_message(v, "", lines)
                    elif fn == 5:
                        dump_enum(v, "", lines)
                    elif fn == 6:
                        dump_service(v, lines)
                except Exception as e:  # пошкоджений фрагмент не зупиняє решту
                    lines.append(f"// parse error: {e!r}")
            out = os.path.join(outdir, re.sub(r"[/\\]", "__", name) + ".txt")
            with open(out, "w", encoding="utf-8") as o:
                o.write("\n".join(lines) + "\n")
            print(f"{name}: {defs} визначень, {len(lines)} рядків -> {out}")
    if not best:
        print("дескрипторів не знайдено (можливо, бінарник стиснений або не використовує protobuf)")


if __name__ == "__main__":
    main()

"""Relations that the code itself proves.

The architect model infers how blocks relate ("B03 feeds B07"). That reading is useful but can be wrong, so this
module adds links that are read straight off the code, with no model involved:

  * a block that defines a function or class, and another block that calls or uses it   -> invokes / reuses
  * a block that defines an UPPER_CASE constant, and the blocks that read it              -> configures
  * a file that imports another picked file                                               -> file link

Each link carries `src: "code"`. When the model named the same pair of blocks, the model's wording is kept and
the link becomes `src: "both"`. The map draws code links solid and model-only links dashed, so a reader can see
which relations are checked and which are a reading.

The scan is deliberately simple (regular expressions, no parser), so it works for any language Codex shows. It
errs towards missing a link rather than inventing one: a name must be defined in one or two blocks only, must
not be a common word, and must appear as a whole identifier outside comments.
"""

from __future__ import annotations

import re
from collections import defaultdict
from pathlib import PurePosixPath

IDENT = re.compile(r"[A-Za-z_$][\w$]*")
CALL = re.compile(r"([A-Za-z_$][\w$]*)\s*\(")

DEFS = {
    "python": [r"^\s*(?:async\s+)?def\s+([A-Za-z_]\w*)", r"^\s*class\s+([A-Za-z_]\w*)", r"^([A-Z][A-Z0-9_]{2,})\s*(?::[^=]+)?=(?!=)"],
    "js": [r"\bfunction\s*\*?\s*([A-Za-z_$][\w$]*)\s*\(", r"^\s*(?:export\s+)?(?:default\s+)?(?:abstract\s+)?class\s+([A-Za-z_$][\w$]*)",
           r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?(?:function\b|\([^)]*\)\s*=>|[A-Za-z_$][\w$]*\s*=>)",
           r"^\s*(?:export\s+)?const\s+([A-Z][A-Z0-9_]{2,})\s*=", r"^\s*(?:export\s+)?(?:interface|type|enum)\s+([A-Za-z_$][\w$]*)",
           r"^\s{2,}(?:async\s+|static\s+|get\s+|set\s+)*([A-Za-z_$][\w$]*)\s*\([^)]*\)\s*\{\s*$"],
    "go": [r"^\s*func\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w*)", r"^\s*type\s+([A-Za-z_]\w*)", r"^\s*const\s+([A-Za-z_]\w*)\s*="],
    "rust": [r"\bfn\s+([A-Za-z_]\w*)", r"\b(?:struct|enum|trait|type)\s+([A-Za-z_]\w*)", r"^\s*(?:pub\s+)?const\s+([A-Z][A-Z0-9_]+)"],
    "c": [r"^(?!\s*(?:return|else|if|while|for|switch|case|do|goto|throw|delete|new|sizeof)\b)\s*(?:static\s+|inline\s+|extern\s+|virtual\s+|__global__\s+|__device__\s+|__host__\s+|constexpr\s+)*"
          r"[A-Za-z_][\w:<>\*&,\s]*?[\s\*&]([A-Za-z_]\w*)\s*\([^;]*$",
          r"^\s*(?:typedef\s+)?(?:struct|class|enum|union)\s+([A-Za-z_]\w*)", r"^\s*#\s*define\s+([A-Za-z_]\w*)"],
    "java": [r"^\s*(?:public|private|protected|static|final|abstract|override|open|suspend|internal|\s)*"
             r"(?:class|interface|enum|object|record)\s+([A-Za-z_]\w*)",
             r"^\s*(?:public|private|protected|static|final|abstract|synchronized|override|open|suspend|internal|\s)+"
             r"[\w<>\[\],\s]*?\b([a-z_]\w*)\s*\([^;]*$", r"^\s*fun\s+(?:[\w.<>]+\.)?([A-Za-z_]\w*)"],
    "ruby": [r"^\s*def\s+(?:self\.)?([A-Za-z_]\w*[?!]?)", r"^\s*(?:class|module)\s+([A-Z]\w*)"],
    "php": [r"\bfunction\s+([A-Za-z_]\w*)", r"^\s*(?:abstract\s+|final\s+)?class\s+([A-Za-z_]\w*)"],
    "verilog": [r"^\s*module\s+([A-Za-z_]\w*)", r"^\s*(?:function|task)\s+(?:automatic\s+)?(?:[\w\[\]:]+\s+)?([A-Za-z_]\w*)"],
    "generic": [r"\b(?:def|function|func|fn|sub|proc|class|struct|module)\s+([A-Za-z_]\w*)"],
}
FAMILY = {"python": "python", "javascript": "js", "typescript": "js", "vue": "js", "svelte": "js", "go": "go",
          "rust": "rust", "c": "c", "cpp": "c", "cuda": "c", "objc": "c", "java": "java", "kotlin": "java",
          "scala": "java", "csharp": "java", "swift": "java", "dart": "java", "ruby": "ruby", "php": "php",
          "verilog": "verilog"}
DEF_RES = {fam: [re.compile(p) for p in pats] for fam, pats in DEFS.items()}

KEYWORDS = set("""
if else elif for while switch case return break continue try catch except finally with as import from
def class function func fn struct enum union new delete this self super true false none null nil
int float double char bool void long short unsigned signed auto const static public private protected
let var await async yield lambda pass raise throw throws typeof instanceof sizeof in is not and or
""".split())
COMMON = set("""
main init run get set start stop update data value values result results item items list dict map key keys
name names path args kwargs config cfg options opts params param model models x y z i j k n m t f fn cb
callback handler handle process step load save read write open close send emit log info debug error warn
test setup build make create add remove reset clear apply call parse format render draw show hide size len
type id ids text msg message line lines file files state ctx context out output input inputs outputs obj
node nodes event events request response req res err e ex tmp buf now time count total index idx default
forward train eval loss done next prev first last min max sum mean copy clone str repr hash equals print
""".split())
STRIP_LINE = {"python": re.compile(r"#[^\n]*"), "js": re.compile(r"//[^\n]*"), "go": re.compile(r"//[^\n]*"),
              "rust": re.compile(r"//[^\n]*"), "c": re.compile(r"//[^\n]*"), "java": re.compile(r"//[^\n]*"),
              "ruby": re.compile(r"#[^\n]*"), "php": re.compile(r"(?://|#)[^\n]*"), "verilog": re.compile(r"//[^\n]*")}
STRING = re.compile(r"(\"(?:[^\"\\\n]|\\.)*\"|'(?:[^'\\\n]|\\.)*'|`(?:[^`\\\n]|\\.)*`)")

MAX_PER_BLOCK = 8
MAX_TOTAL = 4000


def _family(lang: str) -> str:
    return FAMILY.get((lang or "").lower(), "generic")


def _clean(text: str, fam: str) -> str:
    text = STRING.sub('""', text)
    rx = STRIP_LINE.get(fam)
    return rx.sub("", text) if rx else text


def extract_outline(lines: list[dict], lang: str, max_items: int = 80) -> list[tuple[int, str, str]]:
    """Fast static outline: [(line_n, symbol_name, clean_header)] for defs/classes/modules/constants."""
    fam = _family(lang)
    rxs = DEF_RES.get(fam, DEF_RES["generic"])
    out: list[tuple[int, str, str]] = []
    for ln in lines:
        txt = ln["text"]
        if not txt.strip():
            continue
        for rx in rxs:
            m = rx.search(txt)
            if m:
                name = m.group(1)
                if name and name.lower() not in KEYWORDS:
                    out.append((ln["n"], name, txt.strip()[:96]))
                break
        if len(out) >= max_items:
            break
    return out


def block_defs(lines: list[str], fam: str) -> list[str]:
    out: list[str] = []
    for ln in lines:
        for rx in DEF_RES.get(fam, DEF_RES["generic"]):
            m = rx.search(ln)
            if m:
                name = m.group(1)
                if name and name.lower() not in KEYWORDS and name not in out:
                    out.append(name)
                break
    return out


def code_relations(art: dict) -> list[dict]:
    """Block-to-block links proven by definitions and uses. Deterministic: same input, same output."""
    blocks = art.get("blocks") or []
    cells = {c["index"]: c for c in (art.get("doc") or {}).get("cells") or []}
    texts: dict[str, list[str]] = {}
    fams: dict[str, str] = {}
    owner: dict[str, list[str]] = defaultdict(list)
    consts: set[str] = set()
    for b in blocks:
        c = cells.get(b.get("cell_index"))
        if not c:
            continue
        fam = _family(c.get("language") or "")
        c_lines = c["lines"]
        c_start = c.get("start_line") or (c_lines[0]["n"] if c_lines else 1)
        lo_i = max(0, b["start_line"] - c_start)
        hi_i = min(len(c_lines), b["end_line"] - c_start + 1)
        if lo_i < hi_i and c_lines[lo_i]["n"] == b["start_line"]:
            lines = [ln["text"] for ln in c_lines[lo_i:hi_i]]
        else:
            lines = [ln["text"] for ln in c_lines if b["start_line"] <= ln["n"] <= b["end_line"]]
        texts[b["id"]] = lines
        fams[b["id"]] = fam
        for name in block_defs(lines, fam):
            if len(name) < 3 or name.lower() in COMMON or name.startswith("__"):
                continue
            owner[name].append(b["id"])
            if re.fullmatch(r"[A-Z][A-Z0-9_]{2,}", name):
                consts.add(name)
    # a name defined in many places (overloads, per-file helpers) proves nothing about who uses whom
    owner = {k: v for k, v in owner.items() if len(set(v)) <= 2}
    if not owner:
        return []
    owner_keys = set(owner.keys())
    pair_names: dict[tuple[str, str], dict] = {}
    for bid, lines in texts.items():
        fam = fams[bid]
        own = set(block_defs(lines, fam))
        blob = "\n".join(lines)
        cleaned = _clean(blob, fam)
        # Fast C-engine scan over the whole block, intersecting directly with known defined symbols
        found_idents = set(IDENT.findall(cleaned)) & owner_keys
        if not found_idents:
            continue
        found_idents -= own
        if not found_idents:
            continue
        called = set(CALL.findall(cleaned)) & found_idents
        for name in found_idents:
            for target in set(owner[name]):
                if target == bid:
                    continue
                if name in consts:
                    key, kind = (target, bid), "configures"
                elif name in called:
                    key, kind = (bid, target), "invokes"
                else:
                    key, kind = (bid, target), "reuses"
                e = pair_names.setdefault(key, {"kind": kind, "names": []})
                if kind == "invokes" and e["kind"] == "reuses":
                    e["kind"] = "invokes"
                if name not in e["names"]:
                    e["names"].append(name)
    rels = []
    per_block: dict[str, int] = defaultdict(int)
    order = {b["id"]: i for i, b in enumerate(blocks)}
    for (fr, to), e in sorted(pair_names.items(), key=lambda kv: (-len(kv[1]["names"]), order.get(kv[0][0], 0), order.get(kv[0][1], 0))):
        if per_block[fr] >= MAX_PER_BLOCK or per_block[to] >= MAX_PER_BLOCK * 2 or len(rels) >= MAX_TOTAL:
            continue
        names = sorted(e["names"], key=len, reverse=True)[:3]
        shown = ", ".join(f"{n}()" if e["kind"] == "invokes" else n for n in names)
        more = f" and {len(e['names']) - 3} more" if len(e["names"]) > 3 else ""
        why = {"invokes": f"calls {shown}{more}", "configures": f"{shown}{more} is read there",
               "reuses": f"uses {shown}{more}"}[e["kind"]]
        rels.append({"from": fr, "to": to, "kind": e["kind"], "why": why, "src": "code", "names": e["names"][:12]})
        per_block[fr] += 1
        per_block[to] += 1
    return rels


def merge(model_rels: list[dict], code_rels: list[dict]) -> list[dict]:
    """Model relations first (their wording is richer). A code link confirms one model relation, which becomes 'both':
    first a model relation with the same direction, then (for the code links left) an unconfirmed model relation on the
    reverse direction (the model often says 'B03 feeds B04' where the code says 'B04 calls B03'). Every other code link
    stays as its own relation, so two different code links between one pair are never folded into one line."""
    out = []
    ordered: dict[tuple, dict] = {}
    for r in model_rels:
        r = {**r, "src": "both" if r.get("src") == "both" else "model"}
        r.pop("names", None)
        out.append(r)
        ordered.setdefault((r["from"], r["to"]), r)
    confirmed: set[int] = set()

    def confirm(hit: dict, c: dict) -> None:
        hit["src"] = "both"
        hit["names"] = c.get("names") or []
        if not hit.get("why"):
            hit["why"] = c["why"]
        confirmed.add(id(hit))

    left = []
    for c in code_rels:
        hit = ordered.get((c["from"], c["to"]))
        if hit is not None and id(hit) not in confirmed:
            confirm(hit, c)
        else:
            left.append(c)
    for c in left:
        hit = ordered.get((c["to"], c["from"]))
        if hit is not None and id(hit) not in confirmed:
            confirm(hit, c)
        else:
            out.append(dict(c))
    return out


# ---------------------------------------------------------------- file imports (the Files lens)

PY_FROM = re.compile(r"^\s*from\s+(\.*)([\w.]*)\s+import\s+(.+)$")
PY_IMPORT = re.compile(r"^\s*import\s+([\w.]+(?:\s*,\s*[\w.]+)*)")
JS_IMPORT = re.compile(r"""(?:import\s[^'"]*?from\s*|import\s*\(\s*|require\s*\(\s*|^\s*import\s+)['"]([^'"]+)['"]""")
C_INCLUDE = re.compile(r'^\s*#\s*include\s+"([^"]+)"')
GO_IMPORT = re.compile(r'^\s*(?:import\s+)?(?:\w+\s+)?"([\w./-]+)"\s*$')
RS_MOD = re.compile(r"^\s*(?:pub\s+)?mod\s+([a-z_]\w*)\s*;")


def file_links(doc: dict) -> list[dict]:
    """Picked file -> picked file imports. Paths only; unresolvable imports (libraries) are skipped."""
    files = [f["path"] for f in (doc.get("repo") or {}).get("files") or []]
    if len(files) < 2:
        return []
    fileset = set(files)
    by_noext: dict[str, str] = {}
    for p in files:
        pp = PurePosixPath(p)
        by_noext.setdefault(str(pp.with_suffix("")), p)
        if pp.stem in ("__init__", "index", "mod"):
            by_noext.setdefault(str(pp.parent), p)
    py_mod: dict[str, str] = {}
    for p in files:
        if p.endswith(".py"):
            parts = list(PurePosixPath(p).with_suffix("").parts)
            if parts[-1] == "__init__":
                parts = parts[:-1]
            for i in range(len(parts)):
                py_mod.setdefault(".".join(parts[i:]), p)
    text_of: dict[str, list[str]] = defaultdict(list)
    for c in doc.get("cells") or []:
        if c.get("path"):
            text_of[c["path"]].extend(ln["text"] for ln in c["lines"])
    links: dict[tuple[str, str], list[str]] = {}

    def add(a: str, b: str | None, what: str):
        if b and b != a and b in fileset:
            names = links.setdefault((a, b), [])
            if what and what not in names and len(names) < 8:
                names.append(what)

    c_by_tail: dict[str, str] = {}
    go_by_dir: dict[str, str] = {}
    for p in files:
        pp = PurePosixPath(p)
        c_by_tail.setdefault(pp.name, p)
        if p.endswith(".go") and pp.parent.name:
            go_by_dir.setdefault(pp.parent.name, p)

    for path in files:
        pp = PurePosixPath(path)
        ext = pp.suffix.lower()
        for ln in text_of.get(path, [])[:4000]:
            if ext == ".py":
                m = PY_FROM.match(ln)
                if m:
                    dots, mod, names = m.groups()
                    if dots:
                        base = pp.parent
                        for _ in range(len(dots) - 1):
                            base = base.parent
                        target = str(base / mod.replace(".", "/")) if mod else str(base)
                        hit = by_noext.get(target)
                        if not hit and not mod:
                            for nm in re.split(r"[,\s()]+", names):
                                hit2 = by_noext.get(str(base / nm))
                                add(path, hit2, nm)
                        add(path, hit, names.strip(" ()")[:40])
                    else:
                        add(path, py_mod.get(mod), names.strip(" ()")[:40])
                    continue
                m = PY_IMPORT.match(ln)
                if m:
                    for mod in re.split(r"\s*,\s*", m.group(1)):
                        add(path, py_mod.get(mod.split(" as ")[0]), mod)
            elif ext in (".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx", ".vue", ".svelte"):
                for spec in JS_IMPORT.findall(ln):
                    if spec.startswith("."):
                        target = str((pp.parent / spec)).replace("\\", "/")
                        target = _norm_path(target)
                        hit = target if target in fileset else by_noext.get(str(PurePosixPath(target).with_suffix(""))) or by_noext.get(target)
                        add(path, hit, PurePosixPath(spec).name)
            elif ext in (".c", ".h", ".cc", ".cpp", ".hpp", ".cu", ".cuh"):
                m = C_INCLUDE.match(ln)
                if m:
                    target = _norm_path(str(pp.parent / m.group(1)))
                    add(path, target if target in fileset else c_by_tail.get(PurePosixPath(m.group(1)).name), m.group(1))
            elif ext == ".rs":
                m = RS_MOD.match(ln)
                if m:
                    add(path, by_noext.get(str(pp.parent / m.group(1))), m.group(1))
            elif ext == ".go":
                m = GO_IMPORT.match(ln)
                if m:
                    tail = m.group(1).split("/")[-1]
                    add(path, go_by_dir.get(tail), tail)
    return [{"from": a, "to": b, "names": n} for (a, b), n in sorted(links.items())]


def _norm_path(p: str) -> str:
    out: list[str] = []
    for part in p.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if out:
                out.pop()
            continue
        out.append(part)
    return "/".join(out)

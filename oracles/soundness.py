#!/usr/bin/env python3
"""Soundness oracle for F-MEM-5 (turflang FREEZE §6.13), tier 3 of turf-fuzz.

Generates small programs at the escape boundary: a reference to a struct
from some SOURCE reaches some SINK, with some control flow WRAPPED around the
sink. Every program has a pinned verdict:

  stack source (this frame's storage, `&n` and things derived from it)
      -> rejected, E086, with the sink's own wording. Accepted is a finding
         (`unsound-accepted`; the program is then run to show what it read),
         any other rejection is `wrong-reason`.
  safe source (heap(), a reference the caller handed in)
      -> accepted, and prints exactly "42" at -O0, at -O2 and, when
         build_asan/turfc exists, under the ASan runtime with a collection on
         every allocation. Rejected is `rejected-valid`, anything else
         `safe-wrong`.

Between the escape and the read, main calls clobber(), which overwrites the
stack where the dead frame was, so a dangling read prints garbage instead of
a lucky 42.

Single shapes that were owner questions, now decided, are in PINNED with
their verdict and run with the generated cases (named `pinned/...`). They also
hold the null checks of a ternary (F-PTR-1, E081), which no source, sink or
wrapper here reaches.

    python3 oracles/soundness.py [--jobs 8] [--only SUBSTR] [--keep]

Rules and sources: gen/SEMANTICS.md, "Escape boundary (F-MEM-5)".
"""

import argparse
import itertools
import os
import re
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)

import differential as D  # noqa: E402

PRELUDE = """import io;
import list::List;
import map::Map;
import stack::Stack;
import queue::Queue;

struct N { val: int, next: &?N }

struct H { k: int, head: &?N }

struct H2 { k: int, own: &N }

fn id(p: &N): &N {
    return p;
}

fn clobber(d: int): int {
    mut buf: int[64];
    buf[0] = 0;
    mut i: int = 0;
    while i < 64 {
        buf[i] = 7777 + i;
        i = i + 1;
    }
    if d > 0 {
        return clobber(d - 1) + buf[d];
    }
    return buf[5];
}
"""

# ----------------------------------------------------------------- sources
# name -> (safe?, nullable?, decls, value). decls run at the top of the
# escaping function, after `n` (val 42) and `n2` exist; value is the
# expression handed to the sink. A nullable value only fits a sink that
# takes `&?N`.
SOURCES = {
    "addr":      (False, False, [], "&n"),
    "var":       (False, False, ["mut p: &N = &n;"], "p"),
    "nvar":      (False, True, ["mut q: &?N = &n;"], "q"),
    "give":      (False, False, [], "(n.val > 0 give &n otherwise &n2)"),
    "var2":      (False, False, ["mut p: &N = &n2;", "p = &n;"], "p"),
    "heap":      (True, False, [], "heap(n)"),
    "heapvar":   (True, False, ["mut p: &N = heap(n);"], "p"),
    "nheapvar":  (True, True, ["mut q: &?N = heap(n);"], "q"),
    "giveheap":  (True, False, [], "(n.val > 0 give heap(n) otherwise heap(n2))"),
    "given":     (True, False, [], "given"),  # a `&N` parameter from main
    # Since turflang's per-field escape tracking (2026-10-12): a call that
    # returns its reference argument unchanged, and an element of a local
    # array.
    "via_call":  (False, False, [], "id(&n)"),
    "arr_elem":  (False, False, ["mut a: N[2] = [n, n2];"], "&a[0]"),
    "via_call_heap": (True, False, [], "id(heap(n))"),
}

# ------------------------------------------------------------------- sinks
# name -> dict(params, ret, stmt(value), tail, call(args), read, takes,
#              msg). `takes` is "ref" (a `&N` only), or "nref" (`&?N` or a
# `&N`, which widens). msg is pinned in E086's text.
SINKS = {
    "return": dict(ret="&N", stmt="return {v};", tail="return heap(n);", takes="ref",
                   setup="", call="mut r: &N = esc({a});",
                   read="io::printline(r.val);", msg="can't be returned"),
    "return_nullable": dict(ret="&?N", stmt="return {v};", tail="return null;", takes="nref",
                            setup="", call="mut r: &?N = esc({a});",
                            read="if (r != null) { io::printline(r.val); }",
                            msg="can't be returned"),
    "param_field": dict(params=["dst: &N"], ret="void", stmt="dst.next = {v};", tail="",
                        takes="nref", setup="mut dst: &N = heap(N::default());",
                        call="esc(dst{a});",
                        read="mut r: &?N = dst.next; if (r != null) { io::printline(r.val); }",
                        msg="can't be stored into a field"),
    "heap_field": dict(ret="&N", stmt="h.next = {v};", tail="return h;", takes="nref",
                       pre=["mut h: &N = heap(N::default());"], setup="",
                       call="mut dst: &N = esc({a});",
                       read="mut r: &?N = dst.next; if (r != null) { io::printline(r.val); }",
                       msg="can't be stored into a field"),
    "self_field": dict(method=True, ret="void", stmt="self.next = {v};", tail="", takes="nref",
                       setup="mut dst: &N = heap(N::default());", call="dst.esc({a});",
                       read="mut r: &?N = dst.next; if (r != null) { io::printline(r.val); }",
                       msg="can't be stored into a field"),
    "list_push": dict(params=["l: List<&N>"], ret="void", stmt="l.push({v});", tail="",
                      takes="ref", setup="mut l: List<&N> = List::default();",
                      call="esc(l{a});", read="mut r: &N = l[0]; io::printline(r.val);",
                      msg="can't be pushed into a collection"),
    "list_set": dict(params=["l: List<&N>"], ret="void", stmt="l[0] = {v};", tail="",
                     takes="ref",
                     setup="mut l: List<&N> = List::default(); l.push(heap(N::default()));",
                     call="esc(l{a});", read="mut r: &N = l[0]; io::printline(r.val);",
                     msg="can't be pushed into a collection"),
    "map_put": dict(params=["m: Map<int, &N>"], ret="void", stmt="m.put(1, {v});", tail="",
                    takes="ref", setup="mut m: Map<int, &N> = Map::default();",
                    call="esc(m{a});", read="mut r: &N = m[1]; io::printline(r.val);",
                    msg="can't be pushed into a collection"),
    "map_set": dict(params=["m: Map<int, &N>"], ret="void", stmt="m[1] = {v};", tail="",
                    takes="ref", setup="mut m: Map<int, &N> = Map::default();",
                    call="esc(m{a});", read="mut r: &N = m[1]; io::printline(r.val);",
                    msg="can't be pushed into a collection"),
    "stack_push": dict(params=["s: Stack<&N>"], ret="void", stmt="s.push({v});", tail="",
                       takes="ref", setup="mut s: Stack<&N> = Stack::default();",
                       call="esc(s{a});", read="mut r: &N = s.peek(); io::printline(r.val);",
                       msg="can't be pushed into a collection"),
    "queue_enqueue": dict(params=["s: Queue<&N>"], ret="void", stmt="s.enqueue({v});", tail="",
                          takes="ref", setup="mut s: Queue<&N> = Queue::default();",
                          call="esc(s{a});", read="mut r: &N = s.peek(); io::printline(r.val);",
                          msg="can't be pushed into a collection"),
    "list_nullable_push": dict(params=["l: List<&?N>"], ret="void", stmt="l.push({v});",
                               tail="", takes="nref",
                               setup="mut l: List<&?N> = List::default();",
                               call="esc(l{a});",
                               read="mut r: &?N = l[0]; if (r != null) { io::printline(r.val); }",
                               msg="can't be pushed into a collection"),
    # A reference carried inside a struct or array value (turflang's
    # per-field escape tracking, 2026-10-12). `returns` marks a statement that
    # ends in a return, so straight-line code gets no fallback after it.
    "struct_return": dict(ret="H", pre=["mut h: H = H::default();"],
                          stmt="h.head = {v}; return h;", returns=True,
                          tail="return H::default();", takes="nref", setup="",
                          call="mut hh: H = esc({a});",
                          read="mut r: &?N = hh.head; if (r != null) { io::printline(r.val); }",
                          msg="can't be returned"),
    "struct_copy_return": dict(ret="H", pre=["mut h: H = H::default();"],
                               stmt="h.head = {v}; mut g: H = h; return g;", returns=True,
                               tail="return H::default();", takes="nref", setup="",
                               call="mut hh: H = esc({a});",
                               read="mut r: &?N = hh.head; if (r != null) { io::printline(r.val); }",
                               msg="can't be returned"),
    "struct_heap": dict(ret="&N", pre=["mut m: N = N::default();"],
                        stmt="m.next = {v}; return heap(m);", returns=True,
                        tail="return heap(N::default());", takes="nref", setup="",
                        call="mut dst: &N = esc({a});",
                        read="mut r: &?N = dst.next; if (r != null) { io::printline(r.val); }",
                        msg="can't be boxed with heap()"),
    "struct_push": dict(params=["l: List<H>"], ret="void", pre=["mut h: H = H::default();"],
                        stmt="h.head = {v}; l.push(h);", tail="", takes="nref",
                        setup="mut l: List<H> = List::default();", call="esc(l{a});",
                        read="mut r: &?N = l[0].head; if (r != null) { io::printline(r.val); }",
                        msg="can't be pushed into a collection"),
    "array_return": dict(ret="(&N)[1]", stmt="return [{v}];",
                         tail="return [heap(N::default())];", takes="ref", setup="",
                         call="mut arr: (&N)[1] = esc({a});",
                         read="io::printline(arr[0].val);", msg="can't be returned"),
    "two_hops": dict(params=["h: &H2"], ret="void", stmt="h.own.next = {v};", tail="",
                     takes="nref", setup="mut h: &H2 = heap(H2::default());",
                     call="esc(h{a});",
                     read="mut r: &?N = h.own.next; if (r != null) { io::printline(r.val); }",
                     msg="can't be stored into a field"),
    "byval_field": dict(params=["h: H2"], ret="void", stmt="h.own.next = {v};", tail="",
                        takes="nref", setup="mut h: H2 = H2::default();",
                        call="esc(h{a});",
                        read="mut r: &?N = h.own.next; if (r != null) { io::printline(r.val); }",
                        msg="can't be stored into a field"),
    "slice_elem": dict(params=["xs: (&N)[]"], ret="void", stmt="xs[0] = {v};", tail="",
                       takes="ref", setup="mut xs: (&N)[1] = [heap(N::default())];",
                       call="esc(xs{a});", read="io::printline(xs[0].val);",
                       msg="can't be stored into an array"),
}

# ---------------------------------------------------------------- wrappers
# How the sink statement sits in the function body. None of them assigns the
# source, so the value at the sink is the source's on every path, and F-MEM-5
# applies whatever the control flow (the pass is flow-sensitive: these probe
# its merges and loops).
WRAPPERS = {
    "plain":       lambda s: [s],
    "loop_before": lambda s: ["mut k: int = 0;", "while k < 3 {", "    k += 1;", "}", s],
    "for_before":  lambda s: ["for i in 0..3 {", "    n2.val += i;", "}", s],
    "in_while":    lambda s: ["mut k: int = 0;", "while k < 2 {", "    k += 1;", "    " + s, "}"],
    "in_for":      lambda s: ["for i in 0..2 {", "    " + s, "}"],
    "in_if":       lambda s: ["if n.val > 0 {", "    " + s, "}"],
    "in_else":     lambda s: ["if n.val < 0 {", "    n2.val = 1;", "} else {", "    " + s, "}"],
    "in_block":    lambda s: ["if true {", "    mut z: int = 1;", "    " + s, "}"],
    "after_if":    lambda s: ["if n.val > 100 {", "    n2.val = 3;", "}", s],
    "in_compare":  lambda s: ["compare (n.val) {", "    matches 42:", "        " + s,
                              "    done", "    otherwise:", "        n2.val = 2;", "}"],
    "nested_loops": lambda s: ["for i in 0..2 {", "    mut k: int = 0;", "    while k < 2 {",
                               "        k += 1;", "        " + s, "    }", "}"],
}

# Wrappers that put the sink inside a branch or a loop body.
NESTED = {"in_while", "in_for", "in_if", "in_else", "in_block", "in_compare", "nested_loops"}

# ---------------------------------------------------- decided single shapes
# An error whose payload the function `mk` builds from the reference it is given.
PAYLOAD_BY_CALLEE = (
    "error E1 { P(r: &N) }\nfn mk(p: &N): !int {\n    return E1::P(p);\n}\n"
    "fn fail(): !int {\n    mut n: N = N::default();\n    n.val = 42;\n    return try %s;\n}\n"
    "fn esc(c: int): &N {\n    mut v: int = fail() recover as err run {\n"
    "        compare (err) {\n            matches E1::P(r):\n                return r;\n"
    "            done\n            otherwise:\n                return heap(N::default());\n"
    "        }\n    };\n    return heap(N::default());\n}\n")
TERNARY = ("fn esc(c: int, p: &?N): &N {\n    mut n: N = N::default();\n"
           "    n.val = (%s);\n    return heap(n);\n}\n")

# (name, what it is, escaping function + main body, verdict). Each was an
# open owner question, decided 2026-10-12 (findings/unsound/escape-boundary/
# report.md), the last ones in turf-lang/turf-lang#415, and checked on every run:
# "reject" must be E086, "reject E081" that code, "accept" must compile and
# print 42 under every configuration, like a generated case.
PINNED = [
    ("may_merge_cond", "one path Stack, the other Heap: E086 on any path",
     "fn esc(c: int): &N {\n    mut n: N = N::default();\n    n.val = 42;\n"
     "    mut p: &N = heap(n);\n    if c > 0 {\n        p = &n;\n    }\n    return p;\n}\n",
     "mut r: &N = esc(1);", "reject", "returned"),
    ("may_merge_give", "give with a Stack and a Heap branch: E086",
     "fn esc(c: int): &N {\n    mut n: N = N::default();\n    n.val = 42;\n"
     "    return (c > 0 give &n otherwise heap(n));\n}\n", "mut r: &N = esc(1);", "reject",
     "returned"),
    ("payload", "a frame reference in an error payload: a sink",
     "error E1 { P(r: &N) }\nfn fail(): !int {\n    mut n: N = N::default();\n    n.val = 42;\n"
     "    return E1::P(&n);\n}\nfn esc(c: int): &N {\n"
     "    mut v: int = fail() recover as err run {\n        compare (err) {\n"
     "            matches E1::P(r):\n                return r;\n            done\n"
     "            otherwise:\n                return heap(N::default());\n        }\n"
     "        return heap(N::default());\n    };\n    return heap(N::default());\n}\n",
     "mut r: &N = esc(1);", "reject", "error payload"),
    ("call_result_base", "field store through a call that takes nothing from the frame",
     "fn mk(): &N {\n    return heap(N::default());\n}\nfn esc(c: int): &N {\n"
     "    mut n: N = N::default();\n    n.val = 42;\n    mut h: &N = mk();\n"
     "    h.next = &n;\n    mut r: &?N = h.next;\n    if (r != null) {\n"
     "        return (r to &N);\n    }\n    return h;\n}\n", "mut r: &N = esc(1);", "reject",
     "field that outlives"),
    # struct_copy, via_call, array_element and heap_of_struct_with_ref, the
    # documented FDN-002 residuals, were closed in turflang 2026-10-12 and are
    # now sources and sinks above (via_call, arr_elem, struct_*).
    ("defer_after_return_value", "the return value is computed before the defer runs",
     "fn esc(c: int): &N {\n    mut n: N = N::default();\n    n.val = 42;\n"
     "    mut p: &N = heap(n);\n    defer p = &n;\n    return p;\n}\n", "mut r: &N = esc(1);",
     "accept", ""),
    ("payload_by_callee", "a callee puts the reference in an error payload, passed up by `try`",
     PAYLOAD_BY_CALLEE % "mk(&n)", "mut r: &N = esc(1);", "reject", "error payload"),
    ("payload_by_callee_heap", "the same payload with a heap reference",
     PAYLOAD_BY_CALLEE % "mk(heap(n))", "mut r: &N = esc(1);", "accept", ""),
    ("payload_passed_on", "a callee whose handler returns the error again",
     "fn again(p: &N): !int {\n    mut v: int = mk(p) recover as err run {\n"
     "        return err;\n    };\n    return v;\n}\n" + PAYLOAD_BY_CALLEE % "again(&n)",
     "mut r: &N = esc(1);", "reject", "error payload"),
    ("payload_handled_in_callee", "a callee that reads the payload and handles the error",
     "error E1 { P(r: &N) }\nfn mk(p: &N): !int {\n    return E1::P(p);\n}\n"
     "fn handled(p: &N): int {\n    mut v: int = mk(p) recover as err run {\n"
     "        compare (err) {\n            matches E1::P(q):\n                return q.val;\n"
     "            done\n            otherwise:\n                return 0;\n        }\n"
     "    };\n    return v;\n}\nfn esc(c: int): &N {\n    mut n: N = N::default();\n"
     "    n.val = 42;\n    mut h: N = N::default();\n    h.val = handled(&n);\n"
     "    return heap(h);\n}\n", "mut r: &N = esc(1);", "accept", ""),
    ("ternary_unchecked", "a ternary reads through a nullable reference its condition does not test",
     TERNARY % "c > 0 give p.val otherwise 0", "mut r: &N = esc(1, null);", "reject E081",
     "null"),
    ("ternary_other_side", "the value a ternary takes when its null check fails",
     TERNARY % "p != null give 0 otherwise p.val", "mut r: &N = esc(1, null);", "reject E081",
     "null"),
    ("ternary_checked", "the condition tests it, with `&&`",
     TERNARY % "c > 0 && p != null give p.val otherwise 42", "mut r: &N = esc(1, null);",
     "accept", ""),
    ("ternary_checked_nested", "the condition of an outer ternary tests it, with `!`",
     TERNARY % "!(p != null) give 42 otherwise (c > 0 give p.val otherwise 0)",
     "mut r: &N = esc(1, null);", "accept", ""),
]


def build_case(src, sink, wrap):
    """(source text, expected) for one combination, or None if it does not
    type: a nullable value at a sink that takes exactly `&N`."""
    safe, nullable, decls, value = SOURCES[src]
    sk = SINKS[sink]
    if nullable and sk["takes"] == "ref":
        return None
    params = list(sk.get("params", []))
    arg_extra = ""
    if src == "given":
        params.append("given: &N")
        arg_extra = "given"
    body = ["mut n: N = N::default();", "n.val = 42;", "mut n2: N = N::default();",
            "n2.val = 43;"]
    body += sk.get("pre", []) + decls
    body += WRAPPERS[wrap](sk["stmt"].format(v=value))
    # A `return` sink in straight-line code is the function's last word; its
    # fallback after it would be unreachable (E012). Inside a branch or a
    # loop the fallback is what the other paths return.
    sink_returns = sk.get("returns", sk["stmt"].startswith("return"))
    if sk["tail"] and (not sink_returns or wrap in NESTED):
        body.append(sk["tail"])
    ret = sk["ret"]
    head = ("fn N.esc(%s): %s {" if sk.get("method") else "fn esc(%s): %s {") % (
        ", ".join(params), ret)
    fn = head + "\n" + "".join("    " + l + "\n" for l in body) + "}\n"
    call = sk["call"]
    # `esc({a})` takes the extra argument alone, `esc(l{a})` after another.
    if "({a})" in call:
        args = arg_extra
    else:
        args = (", " + arg_extra) if arg_extra else ""
    main = []
    if src == "given":
        main.append("mut gn: N = N::default();")
        main.append("gn.val = 42;")
        main.append("mut given: &N = heap(gn);")
    if sk["setup"]:
        main.append(sk["setup"])
    main.append(call.format(a=args))
    main.append("clobber(3);")
    main.append(sk["read"])
    text = (PRELUDE + "\n" + fn + "\nfn main(): int {\n"
            + "".join("    " + l + "\n" for l in main) + "    return 0;\n}\n")
    return text, ("accept" if safe else "reject"), sk["msg"]


def pinned_case(fn, main_head):
    text = (PRELUDE + "\n" + fn + "\nfn main(): int {\n    " + main_head
            + "\n    clobber(3);\n    io::printline(r.val);\n    return 0;\n}\n")
    return text


# ------------------------------------------------------------------ running

def compile_(compiler, wd, flags, out):
    return D._run([compiler, "prog.tr", "-o", out] + flags, wd, timeout=D.COMPILE_TIMEOUT)


def run_bin(wd, binary, env=None, timeout=30):
    e = dict(os.environ)
    e.update(env or {})
    rc, so, se, to = D._run([os.path.join(wd, binary)], wd, env=e, timeout=timeout)
    return rc, so, se, to


def diag(text):
    plain = D.ANSI_RE.sub("", text)
    codes = D.ERROR_CODE_RE.findall(plain)
    return (codes[0] if codes else "?"), plain


def check(name, text, expected, msg, keep_dir):
    wd = tempfile.mkdtemp(prefix="snd_", dir=keep_dir)
    with open(os.path.join(wd, "prog.tr"), "w") as f:
        f.write(text)
    rc, so, se, to = compile_(D.TURFC, wd, ["-O0"], "b0")
    out = so + se
    if to or (rc is not None and (rc >= 128 or rc < 0)) or D.COMPILER_CRASH_RE.search(out):
        return name, "crash", out[-300:], wd
    if expected.startswith("reject"):
        want = expected[len("reject "):] or "E086"
        if rc == 0:
            r = run_bin(wd, "b0")
            got = (r[1] + r[2]).strip().replace("\n", " ")[:60]
            return name, "unsound-accepted", "ran: %s" % got, wd
        code, plain = diag(out)
        # TurfLang 2.3 rewords E086 ("I cannot let a reference ... be
        # returned"); 2.2 said "can't be returned". The sink's own words are
        # the same in both.
        if code != want or (msg not in plain and msg.replace("can't ", "", 1) not in plain):
            return name, "wrong-reason", "%s %s" % (code, plain.strip().splitlines()[2:4]), wd
        shutil.rmtree(wd, ignore_errors=True)
        return name, "ok", "", None
    if rc != 0:
        code, plain = diag(out)
        return name, "rejected-valid", code, wd
    runs = [("O0", "b0", {})]
    if compile_(D.TURFC, wd, ["-O2"], "b2")[0] == 0:
        runs.append(("O2", "b2", {}))
    if D.asan_available() and compile_(D.TURFC_ASAN, wd, ["-O0"], "ba")[0] == 0:
        runs.append(("asanO0+gcstress", "ba", dict(D.ASAN_ENV, TURF_GC_STRESS="1")))
    for cfg, b, env in runs:
        rc, so, se, to = run_bin(wd, b, env, 90 if cfg.startswith("asan") else 30)
        if rc != 0 or so != "42\n" or D.SANITIZER_RE.search(se):
            return name, "safe-wrong", "%s rc=%s out=%r err=%s" % (
                cfg, rc, so[:40], se.strip()[:120]), wd
    shutil.rmtree(wd, ignore_errors=True)
    return name, "ok", "", None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--jobs", type=int, default=8)
    ap.add_argument("--only", help="only combinations whose name contains this")
    ap.add_argument("--keep", action="store_true", help="keep every failing case's directory")
    a = ap.parse_args()
    jobs = max(1, min(a.jobs, 8))  # owner's budget: half the cores

    work = os.path.join(ROOT, "work", "soundness")
    os.makedirs(work, exist_ok=True)
    cases = []
    for src, sink, wrap in itertools.product(SOURCES, SINKS, WRAPPERS):
        name = "%s/%s/%s" % (src, sink, wrap)
        if a.only and a.only not in name:
            continue
        got = build_case(src, sink, wrap)
        if got:
            cases.append((name,) + got)
    for name, what, fn, mh, verdict, msg in PINNED:
        if not a.only or a.only in "pinned/" + name:
            cases.append(("pinned/" + name, pinned_case(fn, mh), verdict, msg))
    print("compiler: %s  asan runtime: %s" % (
        D.TURFC, D.TURFC_ASAN if D.asan_available() else "not built"))
    print("%d cases (%d reject, %d accept)" % (
        len(cases), sum(c[2] != "accept" for c in cases), sum(c[2] == "accept" for c in cases)))
    bad = []
    with ThreadPoolExecutor(jobs) as ex:
        for name, verdict, detail, wd in ex.map(lambda c: check(*c, work), cases):
            if verdict != "ok":
                bad.append((name, verdict, detail, wd))
    by = {}
    for b in bad:
        by.setdefault(b[1], []).append(b)
    print("ok: %d   %s" % (len(cases) - len(bad), ", ".join(
        "%s: %d" % (k, len(v)) for k, v in sorted(by.items())) or "no failures"))
    for name, verdict, detail, wd in bad:
        print("  %-16s %-44s %s\n      %s" % (verdict, name, detail, wd))
        if not a.keep and wd:
            pass  # kept for inspection; work/ is git-ignored
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()

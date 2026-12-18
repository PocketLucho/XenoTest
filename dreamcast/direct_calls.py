#!/usr/bin/env python3
"""Turn the recompiler's continuation-passing calls into direct C calls.

--target dc output makes every guest `jal` leave the function: the caller
writes its registers back, returns to the trampoline (dc_run), which looks the
callee up, runs it, then looks the caller up again and re-enters it through
its resume switch. That costs a few hundred SH-4 cycles per call, and game
code is full of small calls.

For a `jal` whose target is a compiled function of the same program, this
pass calls it directly instead:

    write back; func_T(cpu);
    if (cpu->pc == return address)   -> reload registers, continue inline
    else                             -> return to the trampoline as before

A callee ends with `cpu->pc = $ra` for its `jr $ra`, so the common case
stays native. Anything else (a callee that jumped elsewhere, longjmp, a call
into an overlay) leaves cpu->pc and the register file as the callee left
them, and the trampoline carries on exactly as it would have.

usage: direct_calls.py <generated dir> [<decls header> ...] [--extern <decls header>]
Every function declared in the given headers (default: the directory's own
*_decls.h) is a valid direct-call target. Functions of a header given with
--extern (the main executable's, for an overlay) are too: they are declared
at the top of the file that calls them, and resolved at link time.
"""
import glob, os, re, sys

FUNC_RE = re.compile(r"^void (func_[0-9A-F]{8}|psx_alias_body_[0-9A-F]{8})\(CPUState\* cpu(?:, uint32_t entry)?\)\n\{\n(.*?)\n^\}\n",
                     re.M | re.S)
LOCAL_RE = re.compile(r"\b(r\d+) = (cpu->(?:gpr\[\d+\]|hi|lo))")
RET_RE = re.compile(r"^dc_ret_stub: (.*?)return;$", re.M)
CPS_RE = re.compile(r"^(\s*)cpu->pc = 0x([0-9A-F]{8})u; goto dc_ret_stub;  /\* CPS jal -> 0x\2 \*/\n(\s*\n)*(block_([0-9A-F]{8}):)", re.M)
LINK_RE = re.compile(r"r31 = 0x([0-9A-F]{8})u;  /\* jal link")
DECL_RE = re.compile(r"^void (func_[0-9A-F]{8})\(CPUState\* cpu\);", re.M)


def rewrite_body(body, funcs, stats, used):
    decl = next((l for l in body.split("\n") if "_dc_r0sink" in l), None)
    m = RET_RE.search(body)
    if decl is None or m is None:
        return body
    spill = m.group(1)
    reload = " ".join(f"{r}={mem};" for r, mem in LOCAL_RE.findall(decl))

    def sub(mm):
        ind, tgt, ret = mm.group(1), mm.group(2), mm.group(5)
        before = body[max(0, mm.start() - 2000):mm.start()]
        links = LINK_RE.findall(before)
        if f"func_{tgt}" not in funcs or not links or links[-1] != ret:
            stats["kept"] += 1
            return mm.group(0)
        stats["direct"] += 1
        used.add(f"func_{tgt}")
        return (f"{ind}{{ {spill}cpu->pc = 0; if (__builtin_expect(g_irq_pending, 0)) dc_irq_slow(cpu, 0x{tgt}u); "
                f"func_{tgt}(cpu); if (__builtin_expect(cpu->pc == 0x{ret}u, 1)) {{ cpu->pc = 0; {reload} goto block_{ret}; }} "
                f"return; }}  /* direct jal -> 0x{tgt} */\n\n{mm.group(4)}")

    return CPS_RE.sub(sub, body)


def main():
    args = sys.argv[1:]
    ext = []
    while "--extern" in args:
        i = args.index("--extern"); ext.append(args[i + 1]); del args[i:i + 2]
    d = args[0]
    heads = args[1:] or glob.glob(os.path.join(d, "*_decls.h"))
    funcs, extern = set(), set()
    for h in heads:
        funcs.update(DECL_RE.findall(open(h, encoding="latin-1").read()))
    for h in ext:
        extern.update(DECL_RE.findall(open(h, encoding="latin-1").read()))
    extern -= funcs
    funcs |= extern
    stats = {"direct": 0, "kept": 0}
    for f in sorted(glob.glob(os.path.join(d, "*.c"))):
        s = open(f, encoding="latin-1").read()
        if "CPS jal" not in s:
            continue
        used = set()
        t = FUNC_RE.sub(lambda m: m.group(0).replace(m.group(2), rewrite_body(m.group(2), funcs, stats, used), 1), s)
        need = sorted(used & extern)
        if need:
            m = re.search(r"^void func_[0-9A-F]{8}\(CPUState\* cpu\)", t, re.M)
            protos = "/* main-program functions called directly (direct_calls.py) */\n" + \
                     "".join(f"void {n}(CPUState* cpu);\n" for n in need) + "\n"
            t = t[:m.start()] + protos + t[m.start():]
        if t != s:
            open(f, "w", encoding="latin-1").write(t)
    print(f"direct calls: {stats['direct']}, left to the trampoline: {stats['kept']}")


if __name__ == "__main__":
    main()

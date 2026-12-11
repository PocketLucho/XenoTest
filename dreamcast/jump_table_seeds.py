#!/usr/bin/env python3
"""Seeds for switch tables the recompiler left unresolved (base address in a
register): their case targets were never compiled, and the game stops with
"no compiled code at ..." when a case is taken (battles froze after the
player's turn).

usage: jump_table_seeds.py <overlay work dir> <load address hex>  > new.seeds

Scans the overlay image for runs of 3+ words pointing into its code, skips
tables the generated code already switches on, and prints the targets that are
not function entries. Use them as `interior` seeds; targets the recompiler
reports with no host function as `call_root` (call_root alone splits
functions and breaks their own resolved tables).
Reads only the private work directory; prints addresses, no game data.
"""
import struct,sys,bisect
d=sys.argv[1]; load=int(sys.argv[2],16)
import glob
raw=open(d+'/image.bin','rb').read(); n=len(raw)
rng=glob.glob(d+'/gen/*_full.ranges')[0]
F=set(); R=[]
for l in open(rng):
    p=l.split()
    if p and p[0]=='F': F.add(int(p[1],16))
    if p and p[0]=='R': R.append((int(p[1],16),int(p[2],16)))
R.sort(); Rs=[s for s,_ in R]
def rid(a):
    i=bisect.bisect_right(Rs,a)-1
    return i if i>=0 and a<R[i][0]+R[i][1] else -1
def incode_word(o): return rid(load+o)>=0
tabs=[]; o=0
while o<=n-4:
    run=[]; p=o
    while p<=n-4 and not incode_word(p):
        v=struct.unpack_from('<I',raw,p)[0]
        if v&3 or rid(v)<0 or (run and abs(v-run[0])>0x2000): break
        run.append(v); p+=4
    if len(run)>=3 and len(set(run))>=2: tabs.append((load+o,run)); o=p
    else: o+=4
import re
src=open(glob.glob(d+'/gen/*_full.c.orig')[0] if glob.glob(d+'/gen/*_full.c.orig') else glob.glob(d+'/gen/*_full.c')[0]).read()
resolved=set(int(x,16) for x in re.findall(r'/\* jump table 0x([0-9A-F]{8})',src))
unres=[(a,run) for a,run in tabs if a not in resolved]
print(len(resolved),'resolved bases;',len(unres),'unresolved tables:',' '.join(hex(a)+'/'+str(len(r)) for a,r in unres),file=sys.stderr)
tabs=unres
new=set()
for a,run in tabs:
    for v in run:
        if v not in F: new.add(v)
print(len(tabs),'tables',len(new),'new targets',file=sys.stderr)
for t in (0x800BFF04,0x800C0680): print(hex(t), t in new, file=sys.stderr)
for v in sorted(new): print(f"call_root 0x{v:08X}")

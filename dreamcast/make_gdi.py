#!/usr/bin/env python3
"""Make a Dreamcast GD-ROM image (.gdi) of the port with your own disc.

For emulators (Flycast, Redream...) and optical-drive emulators on real
hardware (GDEMU, MODE...). Run it on your machine; the result contains your
own copy of the game, so do not share it.

Layout: track 1 (small data track), track 2 (short silent audio track) and
track 3 at LBA 45000 holding an ISO9660 filesystem with the Dreamcast boot
sector (IP.BIN) and the files below; 1ST_READ.BIN sits at LBA 449850, where
the console's boot ROM requires it, so track 3 is about 830 MB:
  1ST_READ.BIN   the port (plain binary of xg_dc.elf; GD-ROMs are not scrambled)
  PSX.EXE        the game's main executable (from your disc)
  DISC.BIN       your raw 2352-byte disc 1 image (read by the CD emulation)
  OV/OV_nn.BIN   compiled overlays (from link_kos.py)

  MV/Mnnnnnn.MPG the disc's movies converted with ffmpeg (MPEG-1 video, MP2
                 audio; nnnnnn = the movie's first sector on the PS1 disc),
                 played by the port instead of the PS1 stream
  MV/INDEX.BIN   first and last sector of each movie

Only the Python standard library is needed, plus ffmpeg for the movies
(found on the PATH, next to this script or in an ffmpeg*/bin folder of the
current one, or given with --ffmpeg). Converted movies are kept in
<out>/movies and reused. Without ffmpeg the movies play from the PS1 stream.

  python make_gdi.py --build kosout --exe SLUS_006.64 --disc disc1.bin --out gdi
"""
import argparse, shutil, struct, subprocess, time
from pathlib import Path

SECTOR = 2048
BOOT_MIN_LBA = 449850


def both16(v): return struct.pack("<H", v) + struct.pack(">H", v)
def both32(v): return struct.pack("<I", v) + struct.pack(">I", v)


def dir_date(t):
    return bytes([t.tm_year - 1900, t.tm_mon, t.tm_mday, t.tm_hour, t.tm_min, t.tm_sec, 0])


def vol_date(t):
    return time.strftime("%Y%m%d%H%M%S00", t).encode() + b"\x00"


def dir_record(name: bytes, lba, size, is_dir, t):
    rec = bytearray(33 + len(name))
    rec[0] = len(rec) + (len(rec) & 1)
    rec[2:10] = both32(lba)
    rec[10:18] = both32(size)
    rec[18:25] = dir_date(t)
    rec[25] = 2 if is_dir else 0
    rec[28:32] = both16(1)
    rec[32] = len(name)
    rec[33:] = name
    if len(rec) & 1:
        rec += b"\x00"
    return bytes(rec)


def sectors(n): return (n + SECTOR - 1) // SECTOR


class Iso:
    """Minimal ISO9660 writer: a root directory and at most one level of
    subdirectories, level-1 names, LBAs offset by `base` (the track start)."""

    def __init__(self, base=0, boot=b"", volume="XENOTEST"):
        self.base, self.boot, self.volume = base, boot, volume
        self.dirs = {"": []}            # dir name -> [(name, source path or bytes)]
        self.min_lba = {}               # (dir, name) -> lowest absolute LBA allowed

    def add(self, path: str, src, min_lba=None):
        d, _, name = path.rpartition("/")
        self.dirs.setdefault(d, []).append((name.upper(), src))
        if min_lba is not None:
            self.min_lba[(d, name.upper())] = min_lba

    @staticmethod
    def size_of(src): return len(src) if isinstance(src, (bytes, bytearray)) else Path(src).stat().st_size

    def write(self, out: Path):
        t = time.gmtime()
        subdirs = [d for d in self.dirs if d]
        # sector map: 0-15 system area, 16 PVD, 17 terminator, 18/19 path tables,
        # then one sector per directory, then file data
        lba = 20
        dir_lba = {"": lba}
        lba += 1
        for d in subdirs:
            dir_lba[d] = lba
            lba += 1
        files = []
        entries = [(d, name, src) for d in [""] + subdirs for name, src in self.dirs[d]]
        # files with a minimum LBA go last, after a run of zero sectors
        entries.sort(key=lambda e: (e[0], e[1]) in self.min_lba)
        for d, name, src in entries:
            n = self.size_of(src)
            lba = max(lba, self.min_lba.get((d, name), 0) - self.base)
            files.append((d, name, src, lba, n))
            lba += max(1, sectors(n))
        total = lba

        def dir_bytes(d):
            parent = ""
            recs = [dir_record(b"\x00", self.base + dir_lba[d], SECTOR, True, t),
                    dir_record(b"\x01", self.base + dir_lba[parent], SECTOR, True, t)]
            # ISO 9660 keeps a directory's entries sorted by name; the boot
            # ROM's lookup relies on it
            ents = []
            if d == "":
                ents += [(s.encode(), dir_record(s.encode(), self.base + dir_lba[s], SECTOR, True, t)) for s in subdirs]
            for fd, name, src, flba, n in files:
                if fd == d:
                    ents.append((name.encode(), dir_record(f"{name};1".encode(), self.base + flba, n, False, t)))
            recs += [r for _, r in sorted(ents)]
            data = b"".join(recs)
            assert len(data) <= SECTOR, "directory larger than one sector"
            return data.ljust(SECTOR, b"\x00")

        def path_table(big):
            p32 = (lambda v: struct.pack(">I", v)) if big else (lambda v: struct.pack("<I", v))
            p16 = (lambda v: struct.pack(">H", v)) if big else (lambda v: struct.pack("<H", v))
            out = bytearray(b"\x01\x00" + p32(self.base + dir_lba[""]) + p16(1) + b"\x00\x00")
            for s in sorted(subdirs):
                nm = s.encode()
                out += bytes([len(nm), 0]) + p32(self.base + dir_lba[s]) + p16(1) + nm + (b"\x00" if len(nm) & 1 else b"")
            return bytes(out)

        lpt, mpt = path_table(False), path_table(True)
        pvd = bytearray(SECTOR)
        pvd[0:7] = b"\x01CD001\x01"
        pvd[8:40] = b"SEGA SEGAKATANA".ljust(32)
        pvd[40:72] = self.volume.encode().ljust(32)
        pvd[80:88] = both32(self.base + total)
        pvd[120:124] = both16(1)
        pvd[124:128] = both16(1)
        pvd[128:132] = both16(SECTOR)
        pvd[132:140] = both32(len(lpt))
        pvd[140:144] = struct.pack("<I", self.base + 18)
        pvd[148:152] = struct.pack(">I", self.base + 19)
        pvd[156:190] = dir_record(b"\x00", self.base + dir_lba[""], SECTOR, True, t)
        for off, ln in ((190, 128), (318, 128), (446, 128), (574, 128), (702, 37), (739, 37), (776, 37)):
            pvd[off:off + ln] = b" " * ln
        pvd[813:830] = vol_date(t)
        pvd[830:847] = vol_date(t)
        pvd[847:864] = b"0" * 16 + b"\x00"
        pvd[864:881] = b"0" * 16 + b"\x00"
        pvd[881] = 1
        term = bytearray(SECTOR)
        term[0:7] = b"\xffCD001\x01"

        with open(out, "wb") as f:
            f.write(self.boot.ljust(16 * SECTOR, b"\x00")[:16 * SECTOR])
            f.write(pvd)
            f.write(term)
            f.write(lpt.ljust(SECTOR, b"\x00"))
            f.write(mpt.ljust(SECTOR, b"\x00"))
            for d in [""] + subdirs:
                f.write(dir_bytes(d))
            zero = b"\x00" * (1 << 20)
            for _, _, src, flba, n in files:
                gap = flba * SECTOR - f.tell()
                while gap > 0:
                    f.write(zero[:min(gap, len(zero))])
                    gap -= len(zero)
                assert f.tell() == flba * SECTOR
                if isinstance(src, (bytes, bytearray)):
                    f.write(src)
                else:
                    with open(src, "rb") as s:
                        shutil.copyfileobj(s, f, 1 << 20)
                pad = max(1, sectors(n)) * SECTOR - n
                f.write(b"\x00" * pad)
        return total


STR_MAGIC = b"\x60\x01\x01\x80"     # an STR video sector's header
MOVIE_FMT = 4                        # bump when the ffmpeg settings change


def find_movies(disc: Path):
    """(first, last) sectors of each STR movie on the disc: runs of video
    sectors, with their interleaved audio, at most 16 sectors apart."""
    runs, cur, lba = [], None, 0
    with open(disc, "rb") as f:
        while True:
            buf = f.read(2352 * 4096)
            if not buf:
                break
            for i in range(0, len(buf) - 2351, 2352):
                if buf[i + 24:i + 28] == STR_MAGIC:
                    if cur and lba - cur[1] <= 16:
                        cur[1] = lba
                        cur[2] += 1
                    else:
                        cur = [lba, lba, 1]
                        runs.append(cur)
                lba += 1
    return [(a, b) for a, b, n in runs if n > 20]


def find_ffmpeg(given):
    if given:
        return str(given)
    found = shutil.which("ffmpeg")
    if found:
        return found
    for root in (Path(__file__).resolve().parent, Path.cwd(), Path(__file__).resolve().parent.parent):
        for pat in ("ffmpeg.exe", "ffmpeg", "ffmpeg*/bin/ffmpeg.exe", "ffmpeg*/bin/ffmpeg"):
            for p in sorted(root.glob(pat)):
                if p.is_file():
                    return str(p)
    return None


def convert_movies(disc: Path, out: Path, ffmpeg):
    """Convert the disc's movies (cached in out/movies); returns
    [(first, last, path)]."""
    movies = find_movies(disc)
    cache = out / "movies"
    cache.mkdir(exist_ok=True)
    done = []
    for i, (first, last) in enumerate(movies):
        mpg = cache / f"M{first:06d}.MPG"
        stamp = cache / f"M{first:06d}.v{MOVIE_FMT}"
        if not (mpg.exists() and stamp.exists() and mpg.stat().st_size):
            print(f"movie {i + 1}/{len(movies)}: sectors {first}-{last}, converting...", flush=True)
            tmp = cache / "movie.str"
            with open(disc, "rb") as f, open(tmp, "wb") as o:
                f.seek(first * 2352)
                o.write(f.read((last - first + 1) * 2352))
            # 15 fps as on the disc (not a standard MPEG-1 rate: -strict
            # unofficial); no B-frames; video capped near 1.3 Mbit/s (denser
            # scenes outrun the console's decoder); MP2 at 32 kHz
            cmd = [ffmpeg, "-hide_banner", "-loglevel", "fatal", "-y", "-f", "psxstr", "-i", str(tmp),
                   "-c:v", "mpeg1video", "-strict", "unofficial", "-b:v", "950k", "-maxrate", "1250k", "-bufsize", "500k", "-qmax", "31", "-bf", "0", "-g", "15",
                   "-c:a", "mp2", "-ar", "32000", "-ac", "2", "-b:a", "128k", "-f", "mpeg", str(mpg)]
            r = subprocess.run(cmd)
            tmp.unlink(missing_ok=True)
            # the demuxer complains at the stream's end; the file is what counts
            if not mpg.exists() or mpg.stat().st_size < 4096:
                print(f"  ffmpeg failed (exit {r.returncode}); this movie plays from the PS1 stream")
                continue
            stamp.write_bytes(b"")
        done.append((first, last, mpg))
    return done


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--build", type=Path, required=True, help="link_kos.py output (IP.BIN, 1ST_READ.BIN, OV/)")
    ap.add_argument("--exe", type=Path, required=True, help="the game's main EXE from your disc 1")
    ap.add_argument("--disc", type=Path, required=True, help="your raw disc 1 image (.bin, 2352-byte sectors)")
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--ffmpeg", help="ffmpeg executable (default: searched for)")
    ap.add_argument("--no-movies", action="store_true", help="leave the movies out (they play from the PS1 stream)")
    a = ap.parse_args()
    a.out.mkdir(parents=True, exist_ok=True)
    if a.disc.stat().st_size % 2352:
        raise SystemExit("disc image is not raw 2352-byte sectors")

    t1 = Iso(volume="XENOTEST")
    t1.add("README.TXT", b"Xenogears Dreamcast port test. The game is in the high-density area.\r\n")
    n1 = t1.write(a.out / "track01.iso")
    n1_pad = max(n1, 300)
    with open(a.out / "track01.iso", "ab") as f:
        f.write(b"\x00" * (n1_pad - n1) * SECTOR)
    t2_lba = n1_pad + 150
    (a.out / "track02.raw").write_bytes(b"\x00" * 2352 * 302)

    # a GD-ROM's boot sector must say GD-ROM: the console's boot ROM refuses
    # a GD image whose IP.BIN says CD-ROM (KOS's default, for CD-Rs) and
    # goes back to its menu (GDEMU: the swirl twice, then GDEMU's menu).
    # The CRC in front of it covers the product number and version only.
    boot = bytearray((a.build / "IP.BIN").read_bytes())
    if boot[0x25:0x2B] == b"CD-ROM":
        boot[0x25:0x2B] = b"GD-ROM"
    t3 = Iso(base=45000, boot=bytes(boot), volume="XENOTEST")
    # the boot ROM only starts a GD-ROM whose boot file begins at or past
    # FAD 450000 (LBA 449850), the outer part of the disc: lower, it shows
    # the swirl, then goes back to its menu. Everything else goes first and
    # the gap is zero-filled, so track 3 is about 830 MB.
    t3.add("1ST_READ.BIN", a.build / "1ST_READ.BIN", min_lba=BOOT_MIN_LBA)
    t3.add("PSX.EXE", a.exe)
    for ov in sorted((a.build / "OV").glob("OV_*.BIN")):
        t3.add(f"OV/{ov.name}", ov)
    t3.add("DISC.BIN", a.disc)
    if not a.no_movies:
        ffmpeg = find_ffmpeg(a.ffmpeg)
        if not ffmpeg:
            print("ffmpeg not found: movies play from the PS1 stream (see --ffmpeg)")
        else:
            movies = convert_movies(a.disc, a.out, ffmpeg)
            for first, last, mpg in movies:
                t3.add(f"MV/{mpg.name}", mpg)
            if movies:
                t3.add("MV/INDEX.BIN", b"".join(struct.pack("<II", f, l) for f, l, _ in movies))
                print(f"{len(movies)} movies, {sum(m.stat().st_size for _, _, m in movies) / 1048576:.0f} MB")
    n3 = t3.write(a.out / "track03.iso")
    if 45000 + n3 > 549150:
        raise SystemExit(f"track 3 is {n3} sectors, more than a GD-ROM holds")
    (a.out / "xenotest.gdi").write_text(
        f"3\n1 0 4 2048 track01.iso 0\n2 {t2_lba} 0 2352 track02.raw 0\n3 45000 4 2048 track03.iso 0\n")
    print(f"{a.out / 'xenotest.gdi'}: track 3 {n3 * SECTOR / 1048576:.0f} MB")


if __name__ == "__main__":
    main()

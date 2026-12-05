bl_info = {
    "name": "UE 4.23 .uasset Importer (Life is Strange Remastered)",
    "author": "community",
    "version": (0, 3, 0),
    "blender": (2, 93, 0),
    "location": "File > Import > Unreal Asset / Map (.uasset, .umap, UE 4.23)",
    "description": "Imports StaticMesh / SkeletalMesh and .umap levels from cooked UE4.23 packages "
                   "with armature, skin weights, materials, lights and volumes",
    "category": "Import-Export",
}

import json
import math
import os
import re
import struct
import zlib

import numpy as np

import bpy
from bpy.props import (BoolProperty, CollectionProperty, EnumProperty, FloatProperty, IntProperty,
                       StringProperty)
from bpy_extras.io_utils import ImportHelper
from mathutils import Matrix, Quaternion, Vector

PACKAGE_TAG = 0x9E2A83C1
MATERIAL_CLASSES = {"Material", "MaterialInstanceConstant", "MaterialInstance",
                    "MaterialInterface", "MaterialInstanceDynamic"}
IMAGE_EXTS = (".png", ".tga", ".dds", ".jpg", ".jpeg", ".bmp", ".exr")


# ==========================================================================
# Low level reader
# ==========================================================================
class Reader:
    def __init__(self, data, pos=0):
        self.d = data
        self.p = pos

    def _u(self, fmt, size):
        v = struct.unpack_from(fmt, self.d, self.p)[0]
        self.p += size
        return v

    def u8(self):
        v = self.d[self.p]
        self.p += 1
        return v

    def i16(self): return self._u('<h', 2)
    def u16(self): return self._u('<H', 2)
    def i32(self): return self._u('<i', 4)
    def u32(self): return self._u('<I', 4)
    def i64(self): return self._u('<q', 8)
    def f32(self): return self._u('<f', 4)
    def skip(self, n): self.p += n

    def fstring(self):
        n = self.i32()
        if n == 0:
            return ""
        if n > 0:
            s = self.d[self.p:self.p + n - 1].decode("latin-1")
            self.p += n
        else:
            n = -n
            s = self.d[self.p:self.p + (n - 1) * 2].decode("utf-16-le")
            self.p += n * 2
        return s


# ==========================================================================
# Package (.uasset + .uexp) - UE 4.23 (FileVersionUE4 = 517)
# ==========================================================================
class Package:
    def __init__(self, path):
        base, _ = os.path.splitext(path)
        with open(path, "rb") as f:
            asset = f.read()
        uexp = b""
        if os.path.exists(base + ".uexp"):
            with open(base + ".uexp", "rb") as f:
                uexp = f.read()
        # export SerialOffset is relative to (uasset + uexp) concatenated
        self.data = asset + uexp
        self.path = path
        self._parse()

    def _parse(self):
        r = Reader(self.data)
        if r.u32() != PACKAGE_TAG:
            raise ValueError("Not a UE4 package (bad magic)")
        legacy = r.i32()
        if legacy >= 0 or legacy < -7:
            raise ValueError("Unsupported legacy file version %d" % legacy)
        if legacy != -4:
            r.i32()
        self.ue4_ver = r.i32()
        self.licensee_ver = r.i32()
        self.unversioned = self.ue4_ver == 0
        if self.unversioned:             # cooked 'unversioned' package: assume UE 4.23 (517)
            self.ue4_ver = 517
        if legacy <= -2:
            for _ in range(r.i32()):
                r.skip(16 + 4)
                if legacy > -6:
                    r.fstring()
        self.total_header_size = r.i32()
        r.fstring()
        self.pkg_flags = r.u32()
        name_count, name_off = r.i32(), r.i32()
        if self.ue4_ver >= 516 and not (self.pkg_flags & 0x80000000):
            r.fstring()
        if self.ue4_ver >= 459:
            r.skip(8)
        export_count, export_off = r.i32(), r.i32()
        import_count, import_off = r.i32(), r.i32()

        r.p = name_off
        self.names = []
        for _ in range(name_count):
            self.names.append(r.fstring())
            if self.ue4_ver >= 504:
                r.skip(4)

        r.p = import_off
        self.imports = []
        for _ in range(import_count):
            cp, cpn, cn, cnn, outer, on, onn = struct.unpack_from('<7i', self.data, r.p)
            r.p += 28
            self.imports.append({"class_pkg": self.name(cp, cpn),
                                 "class": self.name(cn, cnn),
                                 "outer": outer,
                                 "name": self.name(on, onn)})

        r.p = export_off
        self.exports = []
        for _ in range(export_count):
            b = r.p
            cls_idx, sup_idx, tmpl, outer, nm, num, flags = struct.unpack_from('<7i', self.data, b)
            size, offset = struct.unpack_from('<qq', self.data, b + 28)
            r.p += 104
            self.exports.append({"class_index": cls_idx, "outer": outer,
                                 "name": self.name(nm, num),
                                 "size": size, "offset": offset})

    # -- names / references -------------------------------------------------
    def name(self, idx, num=0):
        if idx < 0 or idx >= len(self.names):
            return "<invalid>"
        n = self.names[idx]
        return n if num == 0 else "%s_%d" % (n, num - 1)

    def read_fname(self, r):
        idx = r.i32()
        num = r.i32()
        return self.name(idx, num)

    def class_name(self, exp):
        ci = exp["class_index"]
        if ci < 0 and -ci <= len(self.imports):
            return self.imports[-ci - 1]["name"]
        if ci > 0 and ci <= len(self.exports):
            return self.exports[ci - 1]["name"]
        return "Class"

    def import_package(self, i):
        imp = self.imports[i]
        for _ in range(16):
            if imp["class"] == "Package":
                return imp["name"]
            if imp["outer"] < 0 and -imp["outer"] <= len(self.imports):
                imp = self.imports[-imp["outer"] - 1]
            else:
                break
        return None

    def resolve(self, pidx):
        """FPackageIndex -> dict(kind, name, class, package) or None"""
        if pidx < 0 and -pidx <= len(self.imports):
            imp = self.imports[-pidx - 1]
            return {"kind": "import", "name": imp["name"], "class": imp["class"],
                    "package": self.import_package(-pidx - 1)}
        if 0 < pidx <= len(self.exports):
            e = self.exports[pidx - 1]
            return {"kind": "export", "name": e["name"], "class": self.class_name(e),
                    "package": None}
        return None

    def export_blob(self, exp):
        return self.data[exp["offset"]:exp["offset"] + exp["size"]]


# ==========================================================================
# Tagged property reader (used for material assets)
# ==========================================================================
def read_tag_header(pkg, r):
    name = pkg.read_fname(r)
    if name == "None":
        return None
    ptype = pkg.read_fname(r)
    size = r.i32()
    aidx = r.i32()
    t = {"name": name, "type": ptype, "size": size, "index": aidx}
    if ptype == "StructProperty":
        t["struct"] = pkg.read_fname(r)
        r.skip(16)
    elif ptype == "BoolProperty":
        t["bool"] = r.u8()
    elif ptype in ("ByteProperty", "EnumProperty"):
        t["enum"] = pkg.read_fname(r)
    elif ptype in ("ArrayProperty", "SetProperty"):
        t["inner"] = pkg.read_fname(r)
    elif ptype == "MapProperty":
        t["inner"] = pkg.read_fname(r)
        t["value"] = pkg.read_fname(r)
    if r.u8():
        r.skip(16)
    return t


_INPUT_STRUCTS = {"ExpressionInput": 0, "ScalarMaterialInput": 8, "ColorMaterialInput": 8,
                  "VectorMaterialInput": 16, "Vector2MaterialInput": 12}


def read_expression_input(pkg, r, sname):
    """FExpressionInput is binary in cooked material data (40 bytes):
    OutputIndex, InputName(FName), Mask, MaskR, MaskG, MaskB, MaskA, ExpressionName(FName);
    Scalar/Color inputs add bUseConstant + constant (float / FColor), Vector adds a FVector (12 B)."""
    out = r.i32()
    iname = pkg.read_fname(r)
    mask = tuple(r.i32() for _ in range(5))
    expr = pkg.read_fname(r)
    d = {"_input": True, "out": out, "input": iname, "mask": mask,
         "expr": None if expr in ("None", "<invalid>") else expr, "use_const": False, "const": None}
    extra = _INPUT_STRUCTS[sname]
    if extra:
        d["use_const"] = bool(r.i32())
        if sname == "ScalarMaterialInput":
            d["const"] = r.f32()
        elif sname == "ColorMaterialInput":
            d["const"] = tuple(r.u8() for _ in range(4))
        elif sname == "VectorMaterialInput":
            d["const"] = tuple(r.f32() for _ in range(3))
        else:
            d["const"] = tuple(r.f32() for _ in range(2))
    return d


def read_struct(pkg, r, sname, end, depth):
    if sname in _INPUT_STRUCTS:
        return read_expression_input(pkg, r, sname)
    if sname == "LinearColor":
        return tuple(r.f32() for _ in range(4))
    if sname in ("Vector", "Rotator"):
        return tuple(r.f32() for _ in range(3))
    if sname in ("Vector2D",):
        return tuple(r.f32() for _ in range(2))
    if sname in ("Quat", "Vector4", "Plane"):
        return tuple(r.f32() for _ in range(4))
    if sname == "Color":
        return tuple(r.u8() for _ in range(4))
    if sname == "Guid":
        r.skip(16)
        return None
    if depth > 6:
        return None
    return read_tagged(pkg, r, end, depth + 1)


def read_value(pkg, r, t, end, depth):
    ty = t["type"]
    if ty == "BoolProperty":
        return bool(t.get("bool", 0))
    if ty in ("IntProperty", "ObjectProperty", "UInt32Property", "InterfaceProperty"):
        return r.i32()
    if ty == "FloatProperty":
        return r.f32()
    if ty in ("SoftObjectProperty", "SoftClassProperty"):
        path = pkg.read_fname(r)          # FSoftObjectPath: asset path name + sub-path string
        sub = r.fstring()
        return path + (":" + sub if sub else "")
    if ty == "NameProperty":
        return pkg.read_fname(r)
    if ty == "ByteProperty":
        return r.u8() if t["size"] == 1 else pkg.read_fname(r)
    if ty == "EnumProperty":
        return pkg.read_fname(r)
    if ty == "StructProperty":
        return read_struct(pkg, r, t["struct"], end, depth)
    if ty == "ArrayProperty":
        n = r.i32()
        if n < 0 or n > 100000:
            return None
        inner = t["inner"]
        if inner == "StructProperty":
            it = read_tag_header(pkg, r)
            return [read_struct(pkg, r, it["struct"], end, depth) for _ in range(n)]
        sub = {"type": inner, "size": 1 if inner == "ByteProperty" else 4, "bool": 0}
        return [read_value(pkg, r, sub, end, depth) for _ in range(n)]
    return None


def read_tagged(pkg, r, end, depth=0):
    props = {}
    while r.p + 12 <= end:
        t = read_tag_header(pkg, r)
        if t is None:
            break
        start = r.p
        try:
            val = read_value(pkg, r, t, start + t["size"], depth)
        except Exception:
            val = None
        r.p = start + t["size"]
        key = t["name"] if t["index"] == 0 else "%s[%d]" % (t["name"], t["index"])
        props[key] = val
    return props


# ==========================================================================
# Mesh data location (signature based)
# ==========================================================================
def find_position_buffers(blob):
    """FPositionVertexBuffer: [Stride=12][NumVerts][BulkElemSize=12][BulkCount=NumVerts][floats]"""
    found = []
    for shift in range(4):
        n = (len(blob) - shift) // 4
        if n < 8:
            continue
        a = np.frombuffer(blob, dtype='<u4', count=n, offset=shift)
        m = ((a[:-3] == 12) & (a[2:-1] == 12) & (a[1:-2] == a[3:]) &
             (a[1:-2] >= 3) & (a[1:-2] < 2000000))
        for i in np.nonzero(m)[0]:
            N = int(a[i + 1])
            start = shift + int(i) * 4 + 16
            if start + N * 12 > len(blob):
                continue
            pos = np.frombuffer(blob, '<f4', N * 3, start).reshape(N, 3)
            if not np.isfinite(pos).all() or np.abs(pos).max() > 1e6:
                continue
            found.append((start, N))
    return sorted(set(found))


def parse_uv_buffer(blob, p, N):
    """FStaticMeshVertexBuffer: tangents + texcoords -> (normals, uvs, end)"""
    try:
        p += 2
        ntex, nv, full_uv, hi_tan = struct.unpack_from('<4i', blob, p)
        p += 16
        if nv != N or not (0 <= ntex <= 8):
            return None, None, p
        es, cnt = struct.unpack_from('<2i', blob, p)
        p += 8
        tan = blob[p:p + es * cnt]
        p += es * cnt
        es2, cnt2 = struct.unpack_from('<2i', blob, p)
        p += 8
        uvraw = blob[p:p + es2 * cnt2]
        p += es2 * cnt2

        normals = None
        if len(tan) == N * (16 if hi_tan else 8):
            if hi_tan:
                t = np.frombuffer(tan, '<i2').reshape(N, 8).astype(np.float32)
                normals = t[:, 4:7] / 32767.0
            else:
                # FPackedNormal: signed bytes (verified against real data), w = +-127 handedness
                t = np.frombuffer(tan, '<i1').reshape(N, 8).astype(np.float32)
                normals = t[:, 4:7] / 127.0

        uvs = None
        if ntex > 0 and len(uvraw) >= N * ntex * 4:
            stride = len(uvraw) // N
            if full_uv:
                uvs = np.frombuffer(uvraw, '<f4', N * (stride // 4)).reshape(N, stride // 4)[:, 0:2].copy()
            else:
                uvs = np.frombuffer(uvraw, '<f2', N * (stride // 2)).reshape(N, stride // 2)[:, 0:2] \
                    .astype(np.float32)
        return normals, uvs, p
    except (struct.error, ValueError):
        return None, None, p


def _read_idx(blob, off, N, expect_tris):
    es, cnt = struct.unpack_from('<2i', blob, off)
    if es == 2:
        dtype, count = '<u2', cnt
    elif es == 4:
        dtype, count = '<u4', cnt
    elif es == 1:
        if expect_tris:
            count = expect_tris * 3
            dtype = '<u2' if cnt == count * 2 else '<u4'
        elif cnt % 6 == 0:
            dtype, count = '<u2', cnt // 2
        elif cnt % 12 == 0:
            dtype, count = '<u4', cnt // 4
        else:
            return None
    else:
        return None
    size = np.dtype(dtype).itemsize
    if count < 3 or count % 3 or off + 8 + count * size > len(blob):
        return None
    idx = np.frombuffer(blob, dtype, count, off + 8)
    if idx.max() >= N:
        return None
    return idx.astype(np.int64)


def find_indices(blob, N, expect_tris=None, lo=0):
    best = None
    for shift in range(4):
        n = (len(blob) - shift) // 4
        if n < 4:
            continue
        a = np.frombuffer(blob, '<i4', n, shift)
        es, cnt = a[:-1], a[1:]
        if expect_tris:
            e = expect_tris * 3
            m = (((es == 2) | (es == 4)) & (cnt == e)) | ((es == 1) & ((cnt == e * 2) | (cnt == e * 4)))
        else:
            m = ((((es == 2) | (es == 4)) & (cnt >= 3) & (cnt % 3 == 0)) |
                 ((es == 1) & (cnt >= 6) & (cnt % 6 == 0)))
        for i in np.nonzero(m)[0][:3000]:
            off = shift + 4 * int(i)
            if off < lo or (best is not None and off >= best[0]):
                continue
            idx = _read_idx(blob, off, N, expect_tris)
            if idx is not None:
                best = (off, idx)
                break
    return None if best is None else best[1]


# ---- static mesh sections -------------------------------------------------
def _parse_static_chain(blob, off, N, limit):
    K = struct.unpack_from('<i', blob, off)[0]
    if not (1 <= K <= 64):
        return None
    for E in (28, 32):
        pos, expected, secs, ok = off + 4, 0, [], True
        if pos + K * E > limit:
            continue
        for _ in range(K):
            mat, first, tris, mn, mx, bc, bs = struct.unpack_from('<7i', blob, pos)
            if (first != expected or tris <= 0 or not (0 <= mn <= mx < N) or
                    not (0 <= mat < 64) or bc not in (0, 1) or bs not in (0, 1)):
                ok = False
                break
            if E == 32 and struct.unpack_from('<i', blob, pos + 28)[0] not in (0, 1):
                ok = False
                break
            secs.append({"mat": mat, "first": first, "tris": tris})
            expected += tris * 3
            pos += E
        if ok and max(struct.unpack_from('<i', blob, off + 4 + j * E + 16)[0] for j in range(K)) == N - 1:
            return secs
    return None


def find_static_sections(blob, start, N):
    best = None
    for shift in range(4):
        n = (start - shift) // 4
        if n < 16:
            continue
        a = np.frombuffer(blob, '<i4', n, shift)
        L = n - 8
        K, mat, first, tris = a[0:L], a[1:L + 1], a[2:L + 2], a[3:L + 3]
        mn, mx, b1, b2 = a[4:L + 4], a[5:L + 5], a[6:L + 6], a[7:L + 7]
        m = ((K >= 1) & (K <= 64) & (mat >= 0) & (mat < 64) & (first == 0) & (tris > 0) &
             (mn >= 0) & (mx >= mn) & (mx < N) & (b1 >= 0) & (b1 <= 1) & (b2 >= 0) & (b2 <= 1))
        for i in np.nonzero(m)[0][::-1]:
            off = shift + 4 * int(i)
            if best is not None and off <= best[0]:
                break
            secs = _parse_static_chain(blob, off, N, start)
            if secs:
                best = (off, secs)
                break
    return None if best is None else best[1]


# ---- skeletal mesh sections ----------------------------------------------
def _parse_skel_section(blob, s, N, nbones, nmat):
    """s = offset of the section's FStripDataFlags. Returns dict or None."""
    try:
        mat = struct.unpack_from('<h', blob, s + 2)[0]
        base_index, ntris = struct.unpack_from('<ii', blob, s + 4)
        if not (0 <= mat < nmat + 8) or base_index < 0 or ntris <= 0:
            return None
        for o in range(s + 12, s + 12 + 64):
            bv, cloth, cnt = struct.unpack_from('<Iii', blob, o - 8)
            if cloth != 0 or not (1 <= cnt <= 2048) or bv > N:
                continue
            end = o + 4 + 2 * cnt
            bm = np.frombuffer(blob, '<u2', cnt, o + 4)
            if nbones and bm.max() >= nbones:
                continue
            nv, maxinf = struct.unpack_from('<ii', blob, end)
            if 0 < nv <= N and bv + nv <= N and 1 <= maxinf <= 16:
                return {"mat": mat, "first": base_index, "tris": ntris, "bv": bv,
                        "nv": nv, "bonemap": bm.astype(np.int64), "end": end + 8}
    except (struct.error, ValueError):
        pass
    return None


def find_skel_sections(blob, start, N, nbones, nmat):
    relaxed = None
    for shift in range(4):
        n = (start - shift) // 4
        if n < 16:
            continue
        a = np.frombuffer(blob, '<i4', n, shift)
        K, F, B, T = a[:-3], a[1:-2], a[2:-1], a[3:]
        m = ((K >= 1) & (K <= 32) & ((F & 0xFFFF) < 0x100) & ((F >> 16) >= 0) &
             ((F >> 16) < nmat + 8) & (B == 0) & (T >= 1))
        for i in np.nonzero(m)[0]:
            count = int(a[i])
            pos = shift + 4 * (int(i) + 1)
            secs = []
            for j in range(count):
                sec = _parse_skel_section(blob, pos, N, nbones, nmat)
                if sec is None:
                    break
                if secs:
                    pv = secs[-1]
                    if sec["first"] != pv["first"] + 3 * pv["tris"] or sec["bv"] != pv["bv"] + pv["nv"]:
                        break
                elif sec["first"] != 0 or sec["bv"] != 0:
                    break
                secs.append(sec)
                if j == count - 1:
                    break
                nxt = None
                pv = sec
                for ns in range(sec["end"], sec["end"] + 512):
                    cand = _parse_skel_section(blob, ns, N, nbones, nmat)
                    if cand and cand["first"] == pv["first"] + 3 * pv["tris"] and \
                            cand["bv"] == pv["bv"] + pv["nv"]:
                        nxt = ns
                        break
                if nxt is None:
                    break
                pos = nxt
            if len(secs) == count:
                if secs[-1]["bv"] + secs[-1]["nv"] == N:
                    return secs
                if relaxed is None:
                    relaxed = secs
    return relaxed


# ---- skin weights ---------------------------------------------------------
def find_skin_weights(blob, N, lo):
    """FSkinWeightVertexBuffer: per vertex [bone idx x k][weight x k], k = 4 or 8."""
    for shift in range(4):
        n = (len(blob) - shift) // 4
        if n < 4:
            continue
        a = np.frombuffer(blob, '<i4', n, shift).astype(np.int64)
        es, cnt = a[:-1], a[1:]
        m = (((es == 8) | (es == 16)) & (cnt == N)) | ((es == 1) & ((cnt == N * 8) | (cnt == N * 16)))
        for i in np.nonzero(m)[0]:
            off = shift + 4 * int(i)
            if off < lo:
                continue
            stride = int(es[i] * cnt[i]) // N
            ds = off + 8
            if ds + N * stride > len(blob):
                continue
            arr = np.frombuffer(blob, '<u1', N * stride, ds).reshape(N, stride)
            k = stride // 2
            w = arr[:, k:]
            if (w.astype(np.int32).sum(axis=1) == 255).mean() > 0.9:
                return arr[:, :k].copy(), w.copy()
    return None


# ---- reference skeleton ---------------------------------------------------
def _try_skeleton(blob, pkg, off):
    nn = len(pkg.names)
    try:
        n = struct.unpack_from('<i', blob, off)[0]
        if n < 1:
            return None
        p = off + 4
        names, parents = [], []
        for j in range(n):
            idx, num, par = struct.unpack_from('<3i', blob, p)
            p += 12
            if not (0 <= idx < nn) or not (-1 <= par < j):
                return None
            names.append(pkg.name(idx, num))
            parents.append(par)
        if struct.unpack_from('<i', blob, p)[0] != n:
            return None
        p += 4
        if p + n * 40 > len(blob):
            return None
        xf = np.frombuffer(blob, '<f4', n * 10, p).reshape(n, 10)
        if not np.isfinite(xf).all():
            return None
        if not np.all(np.abs(np.linalg.norm(xf[:, :4], axis=1) - 1.0) < 0.05):
            return None
        return {"names": names, "parents": parents, "quat": xf[:, :4].copy(),
                "loc": xf[:, 4:7].copy(), "scale": xf[:, 7:10].copy(), "end": p + n * 40}
    except (struct.error, ValueError):
        return None


def find_ref_skeleton(blob, pkg):
    """FReferenceSkeleton: [N][N x (FName,int parent)][N][N x FTransform(10 floats)]"""
    nn = len(pkg.names)
    for shift in range(4):
        n = (len(blob) - shift) // 4
        if n < 20:
            continue
        a = np.frombuffer(blob, '<i4', n, shift)
        m = ((a[:-3] >= 1) & (a[:-3] <= 2048) & (a[1:-2] >= 0) & (a[1:-2] < nn) &
             (a[2:-1] >= 0) & (a[2:-1] < 100000) & (a[3:] == -1))
        for i in np.nonzero(m)[0]:
            res = _try_skeleton(blob, pkg, shift + 4 * int(i))
            if res:
                return res
    return None


# ---- material slots -------------------------------------------------------
def _try_slots(blob, pkg, off, stride):
    nn, ni = len(pkg.names), len(pkg.imports)
    try:
        K = struct.unpack_from('<i', blob, off)[0]
        if not (1 <= K <= 128) or off + 4 + K * stride > len(blob):
            return None
        uv_off = {36: 12, 40: 16, 44: 20}[stride]
        slots = []
        for j in range(K):
            b = off + 4 + j * stride
            ref, nidx, nnum = struct.unpack_from('<3i', blob, b)
            f1, f2 = struct.unpack_from('<2i', blob, b + uv_off)
            if not (-ni <= ref <= 0) or not (0 <= nidx < nn) or not (0 <= nnum < 100000):
                return None
            if ref != 0 and pkg.imports[-ref - 1]["class"] not in MATERIAL_CLASSES:
                return None
            if f1 not in (0, 1) or f2 not in (0, 1):
                return None
            slots.append({"ref": ref, "slot": pkg.name(nidx, nnum)})
        return slots
    except (struct.error, IndexError):
        return None


def find_material_slots(blob, pkg):
    ni = len(pkg.imports)
    for stride in (40, 36, 44):
        for shift in range(4):
            n = (len(blob) - shift) // 4
            if n < 20:
                continue
            a = np.frombuffer(blob, '<i4', n, shift)
            m = (a[:-1] >= 1) & (a[:-1] <= 128) & (a[1:] < 0) & (a[1:] >= -ni)
            for i in np.nonzero(m)[0]:
                res = _try_slots(blob, pkg, shift + 4 * int(i), stride)
                if res:
                    return res
    return None



# ---- deterministic USkeletalMesh walker (verified on CH_S_Max01, UE 4.23 cooked) ----------
def _parse_skel_section_seq(blob, p, nbones):
    mat = struct.unpack_from('<h', blob, p + 2)[0]
    first, tris = struct.unpack_from('<ii', blob, p + 4)
    rt, cs, bv, cloth, cnt = struct.unpack_from('<5i', blob, p + 12)
    if cloth != 0 or not (1 <= cnt <= 4096) or tris <= 0 or mat < 0:
        return None
    bm = np.frombuffer(blob, '<u2', cnt, p + 32)
    if bm.max() >= nbones:
        return None
    q = p + 32 + 2 * cnt
    nv, maxinf = struct.unpack_from('<2i', blob, q)
    q += 8 + 2 + 16 + 4                    # int16 cloth asset idx + FClothingSectionData
    ndup = struct.unpack_from('<i', blob, q)[0]
    q += 4 + 4 * ndup                      # DuplicatedVertexIndices
    npair = struct.unpack_from('<i', blob, q)[0]
    if ndup < 0 or npair != nv:
        return None
    q += 8 + 8 * npair                     # count, 4-byte field, (length,index) pairs
    return {"mat": mat, "first": first, "tris": tris, "bv": bv, "nv": nv,
            "bonemap": bm.astype(np.int64), "end": q}


def parse_skeletal_sequential(pkg, blob):
    """Walk the native USkeletalMesh data from the end of its tagged properties.
    Returns None (-> signature fallback) if any step fails validation."""
    try:
        r = Reader(blob)
        props = read_tagged(pkg, r, len(blob))
        p = r.p
        if struct.unpack_from('<i', blob, p)[0]:
            p += 16
        p += 4 + 2 + 28                    # guid flag, FStripDataFlags, FBoxSphereBounds
        nmat = struct.unpack_from('<i', blob, p)[0]
        p += 4
        if not (0 <= nmat <= 256):
            return None
        slots = []
        for _ in range(nmat):              # FSkeletalMaterial: 40 bytes in this build
            ref, ni, nn = struct.unpack_from('<3i', blob, p)
            f1, f2 = struct.unpack_from('<2i', blob, p + 16)
            if f1 not in (0, 1) or f2 not in (0, 1):
                return None
            slots.append({"ref": ref, "slot": pkg.name(ni, nn)})
            p += 40
        skel = _try_skeleton(blob, pkg, p)
        if not skel:
            return None
        p = skel["end"]
        mc = struct.unpack_from('<i', blob, p)[0]
        p += 4 + 12 * mc                   # NameToIndexMap
        cooked, nlod = struct.unpack_from('<2i', blob, p)
        if cooked != 1 or not (1 <= nlod <= 16):
            return None
        p += 8 + 2                         # LOD0 FStripDataFlags
        nsec = struct.unpack_from('<i', blob, p)[0]
        p += 4
        if not (1 <= nsec <= 64):
            return None
        nb = len(skel["names"])
        secs = []
        for _ in range(nsec):
            sec = _parse_skel_section_seq(blob, p, nb)
            if sec is None:
                return None
            if secs and (sec["first"] != secs[-1]["first"] + 3 * secs[-1]["tris"] or
                         sec["bv"] != secs[-1]["bv"] + secs[-1]["nv"]):
                return None
            secs.append(sec)
            p = sec["end"]
        N = secs[-1]["bv"] + secs[-1]["nv"]
        es, cnt = struct.unpack_from('<2i', blob, p + 1)     # uint8 DataTypeSize, then bulk array
        if es not in (2, 4) or cnt != sum(x["tris"] for x in secs) * 3:
            return None
        idx = np.frombuffer(blob, '<u2' if es == 2 else '<u4', cnt, p + 9).astype(np.int64)
        if idx.max() >= N:
            return None
        p += 9 + cnt * es
        for _ in range(2):                 # ActiveBoneIndices, RequiredBones
            c = struct.unpack_from('<i', blob, p)[0]
            p += 4 + 2 * c
        if struct.unpack_from('<4i', blob, p) != (12, N, 12, N):
            return None
        return {"slots": slots, "skeleton": skel, "sections": secs, "indices": idx,
                "start": p + 16, "N": N, "props": props}
    except (struct.error, ValueError, IndexError, KeyError):
        return None


# ==========================================================================
# Skeleton asset (USkeleton) - shared rig, a superset of the mesh's own bones
# ==========================================================================
def parse_skeleton_asset(pkg):
    """-> reference skeleton dict (same shape as the mesh's) or None.
    Layout after the tagged props: guid flag(4), FReferenceSkeleton, retarget-pose map, GUID, smart names."""
    exp = next((e for e in pkg.exports if pkg.class_name(e) == "Skeleton"), None)
    if exp is None:
        return None
    blob = pkg.export_blob(exp)
    r = Reader(blob)
    read_tagged(pkg, r, len(blob))
    p = r.p + 4
    if struct.unpack_from('<i', blob, r.p)[0]:
        p += 16
    skel = _try_skeleton(blob, pkg, p)
    return skel or find_ref_skeleton(blob, pkg)


def merge_skeletons(mesh_skel, asset_skel):
    """Full skeleton-asset hierarchy; bones that exist in the mesh take the MESH rest pose
    (the geometry is bound to it, and it differs slightly from the asset's on a few bones),
    the others keep the asset's reference pose.
    UE bone names are FNames, which compare CASE-INSENSITIVELY (a mesh may say 'LeftForeArm' where the
    skeleton says 'LeftForearm'), so matching is by lower-cased name. Mesh bones that the asset lacks are
    appended under their mesh parent instead of being dropped. 'alias' maps each mesh bone index to the
    name used in the merged rig (vertex groups must use it)."""
    names = list(asset_skel["names"])
    parents = list(asset_skel["parents"])
    quat, loc, scale = ([x for x in asset_skel[k]] for k in ("quat", "loc", "scale"))
    ai = {n.lower(): j for j, n in enumerate(names)}
    mesh_to_rig = []
    used = 0
    extra = []
    for i, n in enumerate(mesh_skel["names"]):
        j = ai.get(n.lower())
        if j is not None:
            quat[j], loc[j], scale[j] = mesh_skel["quat"][i], mesh_skel["loc"][i], mesh_skel["scale"][i]
            used += 1
        else:
            par = mesh_skel["parents"][i]
            pj = mesh_to_rig[par] if par >= 0 else -1
            names.append(n)
            parents.append(pj)
            quat.append(mesh_skel["quat"][i])
            loc.append(mesh_skel["loc"][i])
            scale.append(mesh_skel["scale"][i])
            j = len(names) - 1
            ai[n.lower()] = j
            extra.append(n)
        mesh_to_rig.append(j)
    return {"names": names, "parents": parents, "quat": np.array(quat, dtype=np.float32),
            "loc": np.array(loc, dtype=np.float32), "scale": np.array(scale, dtype=np.float32),
            "mesh_bones": used, "mesh_to_rig": mesh_to_rig, "extra": extra}


# ==========================================================================
# Mesh extraction
# ==========================================================================
def extract_mesh(pkg, exp, skeletal):
    blob = pkg.export_blob(exp)
    seq = parse_skeletal_sequential(pkg, blob) if skeletal else None
    if seq:
        start, N = seq["start"], seq["N"]
        slots, skel, sections = seq["slots"], seq["skeleton"], seq["sections"]
        faces = seq["indices"].reshape(-1, 3)
        nbones = len(skel["names"])
    else:
        bufs = find_position_buffers(blob)
        if not bufs:
            return None
        start, N = bufs[0]                  # first buffer = LOD0
        slots = find_material_slots(blob, pkg) or []
        skel = find_ref_skeleton(blob, pkg) if skeletal else None
        nbones = len(skel["names"]) if skel else 0
        if skeletal:
            sections = find_skel_sections(blob, start, N, nbones, len(slots))
        else:
            sections = find_static_sections(blob, start, N)
        expect = sum(s["tris"] for s in sections) if sections else None
        idx = find_indices(blob, N, expect, lo=0 if skeletal else start)
        if idx is None and expect:
            idx = find_indices(blob, N, None, lo=0)
        if idx is None:
            return None
        faces = idx.reshape(-1, 3)
    pos = np.frombuffer(blob, '<f4', N * 3, start).reshape(N, 3).copy()
    end_pos = start + N * 12
    normals, uvs, _ = parse_uv_buffer(blob, end_pos, N)

    tri_mat = np.zeros(len(faces), dtype=np.int32)
    if sections:
        for s in sections:
            a = s["first"] // 3
            tri_mat[a:a + s["tris"]] = s["mat"]

    skel_ref = None
    try:
        props = seq["props"] if seq else read_tagged(pkg, Reader(blob), len(blob))
        sref = props.get("Skeleton")
        skel_ref = pkg.resolve(sref) if isinstance(sref, int) else None
    except Exception:
        pass

    out = {"pos": pos, "normals": normals, "uvs": uvs, "faces": faces, "skeleton_ref": skel_ref,
           "tri_mat": tri_mat, "slots": slots, "skeleton": skel,
           "sections": sections, "bones": None, "weights": None}

    if skeletal and skel:
        sw = find_skin_weights(blob, N, end_pos)
        if sw is not None:
            local, weights = sw
            glob = local.astype(np.int64)
            if sections:
                for s in sections:
                    sl = slice(s["bv"], s["bv"] + s["nv"])
                    lut = s["bonemap"]
                    glob[sl] = lut[np.minimum(local[sl], len(lut) - 1)]
            glob = np.clip(glob, 0, nbones - 1)
            out["bones"], out["weights"] = glob, weights
    return out


# ==========================================================================
# Texture2D decoding (cooked UE 4.23: BC1/BC3/BC5/BGRA8)
# ==========================================================================

def _rgb565(c):
    r = ((c >> 11) & 31).astype(np.float32) * (255.0 / 31)
    g = ((c >> 5) & 63).astype(np.float32) * (255.0 / 63)
    b = (c & 31).astype(np.float32) * (255.0 / 31)
    return np.stack([r, g, b], axis=-1)

def _bc1(blocks, force_opaque4=False):
    """blocks: (n,8) uint8 -> (n,16,4) uint8 RGBA"""
    n = len(blocks)
    c0 = blocks[:, 0].astype(np.uint16) | (blocks[:, 1].astype(np.uint16) << 8)
    c1 = blocks[:, 2].astype(np.uint16) | (blocks[:, 3].astype(np.uint16) << 8)
    p0, p1 = _rgb565(c0), _rgb565(c1)
    pal = np.zeros((n, 4, 4), np.float32)
    pal[:, :, 3] = 255
    pal[:, 0, :3], pal[:, 1, :3] = p0, p1
    four = (c0 > c1) | force_opaque4
    pal[:, 2, :3] = np.where(four[:, None], (2 * p0 + p1) / 3, (p0 + p1) / 2)
    pal[:, 3, :3] = np.where(four[:, None], (p0 + 2 * p1) / 3, 0)
    pal[:, 3, 3] = np.where(four, 255, 0)
    bits = np.ascontiguousarray(blocks[:, 4:8]).view('<u4')[:, 0]
    idx = (bits[:, None] >> (2 * np.arange(16, dtype=np.uint32))) & 3
    return np.clip(np.rint(pal[np.arange(n)[:, None], idx]), 0, 255).astype(np.uint8)

def _bc4(blocks):
    """blocks: (n,8) uint8 -> (n,16) uint8"""
    n = len(blocks)
    a0 = blocks[:, 0].astype(np.float32)
    a1 = blocks[:, 1].astype(np.float32)
    pal = np.zeros((n, 8), np.float32)
    pal[:, 0], pal[:, 1] = a0, a1
    gt = a0 > a1
    for i in range(1, 7):
        pal[:, i + 1] = np.where(gt, ((7 - i) * a0 + i * a1) / 7.0,
                                 ((5 - i) * a0 + i * a1) / 5.0 if i <= 4 else (0.0 if i == 5 else 255.0))
    # 6-value mode: entries 6,7 are 0 and 255
    pal[:, 6] = np.where(gt, pal[:, 6], 0.0)
    pal[:, 7] = np.where(gt, pal[:, 7], 255.0)
    raw = np.zeros((n, 8), np.uint8)
    raw[:, :6] = blocks[:, 2:8]
    bits = np.ascontiguousarray(raw).view('<u8')[:, 0]
    idx = ((bits[:, None] >> (3 * np.arange(16, dtype=np.uint64))) & 7).astype(np.int64)
    return np.clip(np.rint(pal[np.arange(n)[:, None], idx]), 0, 255).astype(np.uint8)

def _assemble(px, w, h, ch):
    bx, by = max(1, (w + 3) // 4), max(1, (h + 3) // 4)
    img = px.reshape(by, bx, 4, 4, ch).transpose(0, 2, 1, 3, 4).reshape(by * 4, bx * 4, ch)
    return img[:h, :w]

def decode_pixels(fmt, w, h, data):
    """-> (h,w,4) uint8 RGBA (top row first) or None if unsupported"""
    bx, by = max(1, (w + 3) // 4), max(1, (h + 3) // 4)
    nb = bx * by
    if fmt == "PF_DXT1":
        blk = np.frombuffer(data, np.uint8, nb * 8).reshape(nb, 8)
        return _assemble(_bc1(blk), w, h, 4)
    if fmt in ("PF_DXT5", "PF_DXT3"):
        blk = np.frombuffer(data, np.uint8, nb * 16).reshape(nb, 16)
        col = _bc1(blk[:, 8:], force_opaque4=True)
        if fmt == "PF_DXT5":
            col[:, :, 3] = _bc4(blk[:, :8])
        else:
            a = np.zeros((nb, 16), np.uint8)
            for i in range(16):
                byte = blk[:, i // 2]
                a[:, i] = ((byte >> (4 * (i & 1))) & 15) * 17
            col[:, :, 3] = a
        return _assemble(col, w, h, 4)
    if fmt == "PF_BC5":
        blk = np.frombuffer(data, np.uint8, nb * 16).reshape(nb, 16)
        r, g = _bc4(blk[:, :8]), _bc4(blk[:, 8:])
        x, y = r / 127.5 - 1.0, g / 127.5 - 1.0
        z = np.sqrt(np.clip(1.0 - x * x - y * y, 0, 1))
        out = np.stack([r, g, np.rint((z + 1) * 127.5).astype(np.uint8),
                        np.full_like(r, 255)], axis=-1).astype(np.uint8)
        return _assemble(out, w, h, 4)
    if fmt == "PF_B8G8R8A8":
        a = np.frombuffer(data, np.uint8, w * h * 4).reshape(h, w, 4)
        return a[:, :, [2, 1, 0, 3]].copy()
    if fmt == "PF_G8":
        a = np.frombuffer(data, np.uint8, w * h).reshape(h, w)
        return np.stack([a, a, a, np.full_like(a, 255)], axis=-1)
    return None


def decode_texture_package(pkg, path, with_raw=False):
    """Decode the largest available mip of the Texture2D in `pkg` -> (w, h, rgba uint8) or None.
    Mip payloads can be inline, in a sibling .ubulk, or (merged single-file packages) appended
    after the last export with offsets relative to the start of that region."""
    exp = next((e for e in pkg.exports if pkg.class_name(e) == "Texture2D"), None)
    if exp is None:
        return None
    blob = pkg.export_blob(exp)
    r = Reader(blob)
    read_tagged(pkg, r, len(blob))
    p = r.p
    if struct.unpack_from('<i', blob, p)[0]:
        p += 16
    p += 4 + 4                              # guid flag, 2 x FStripDataFlags
    if struct.unpack_from('<i', blob, p)[0] != 1:
        return None                         # not cooked
    p += 4
    p += 8 + 8                              # pixel format FName, skip offset
    sx, sy, packed = struct.unpack_from('<3i', blob, p)
    p += 12
    n = struct.unpack_from('<i', blob, p)[0]
    p += 4
    fmt = blob[p:p + n - 1].decode("latin-1")
    p += n
    first, nmips = struct.unpack_from('<2i', blob, p)
    p += 8
    bulk_base = max(e["offset"] + e["size"] for e in pkg.exports)
    ubulk_path = os.path.splitext(path)[0] + ".ubulk"
    ubulk = open(ubulk_path, "rb").read() if os.path.exists(ubulk_path) else None
    for _ in range(nmips):
        cooked, flags, cnt, sod = struct.unpack_from('<4i', blob, p)
        off = struct.unpack_from('<q', blob, p + 16)[0]
        p += 24
        data = None
        if flags & 0x40 or not (flags & 0x501):
            data = blob[p:p + sod]             # inline payload follows the header
            p += sod
        elif flags & 0x500:                    # separate file
            if ubulk is not None:
                data = ubulk[off:off + sod]
            else:
                data = pkg.data[bulk_base + off:bulk_base + off + sod]
        else:                                  # payload at end of file (absolute offset)
            data = pkg.data[off:off + sod]
        w, h, _z = struct.unpack_from('<3i', blob, p)
        p += 12
        if data is not None and len(data) == sod and not (flags & 0x2):
            try:
                px = decode_pixels(fmt, w, h, data)
            except ValueError:
                px = None
            if px is not None:
                if with_raw:
                    return w, h, np.ascontiguousarray(px), fmt, bytes(data)
                return w, h, np.ascontiguousarray(px)
    return None


# ==========================================================================
# Texture export (PNG / TGA / DDS) - pure Python, no dependency on Blender's image writer
# ==========================================================================
TEXTURE_FORMATS = (("PNG", "PNG", "Lossless, widely supported"),
                   ("TGA", "TGA", "Uncompressed 32-bit, top-left origin"),
                   ("DDS", "DDS", "Keeps the game's DXT1/DXT3/DXT5/BC5 blocks when possible, else uncompressed BGRA"))


def write_png(path, rgba):
    h, w = rgba.shape[:2]
    raw = np.concatenate([np.zeros((h, 1), np.uint8), rgba.reshape(h, w * 4)], axis=1).tobytes()

    def chunk(tag, data):
        c = struct.pack(">I", len(data)) + tag + data
        return c + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    with open(path, "wb") as f:
        f.write(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
                + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b""))


def write_tga(path, rgba):
    h, w = rgba.shape[:2]
    head = struct.pack("<BBBHHBHHHHBB", 0, 0, 2, 0, 0, 0, 0, 0, w, h, 32, 8 | 0x20)   # top-left origin
    with open(path, "wb") as f:
        f.write(head + np.ascontiguousarray(rgba[:, :, [2, 1, 0, 3]]).tobytes())


def write_dds(path, w, h, rgba, fmt=None, raw=None):
    """Legacy-header DDS. DXT1/3/5 and BC5 keep their original blocks (top mip); anything else is BGRA8."""
    four = {"PF_DXT1": b"DXT1", "PF_DXT3": b"DXT3", "PF_DXT5": b"DXT5", "PF_BC5": b"ATI2"}.get(fmt)
    flags = 0x1 | 0x2 | 0x4 | 0x1000                     # CAPS | HEIGHT | WIDTH | PIXELFORMAT
    if four and raw:
        bx, by = max(1, (w + 3) // 4), max(1, (h + 3) // 4)
        size = bx * by * (8 if four == b"DXT1" else 16)
        body = raw[:size]
        pf = struct.pack("<II4sIIIII", 32, 0x4, four, 0, 0, 0, 0, 0)
        flags |= 0x80000                                   # LINEARSIZE
        pitch = size
    else:
        body = np.ascontiguousarray(rgba[:, :, [2, 1, 0, 3]]).tobytes()
        pf = struct.pack("<IIIIIIII", 32, 0x41, 0, 32, 0x00FF0000, 0x0000FF00, 0x000000FF, 0xFF000000)
        flags |= 0x8                                       # PITCH
        pitch = w * 4
    header = struct.pack("<4sIIIIIII44s", b"DDS ", 124, flags, h, w, pitch, 0, 1, b"\0" * 44) + pf \
        + struct.pack("<IIIII", 0x1000, 0, 0, 0, 0)
    with open(path, "wb") as f:
        f.write(header + body)


def export_texture_file(out_dir, name, res, fmt):
    """res = decode_texture_package(..., with_raw=True) result. Returns the written path."""
    w, h, rgba, pf, raw = res
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, name + "." + fmt.lower())
    if fmt == "PNG":
        write_png(path, rgba)
    elif fmt == "TGA":
        write_tga(path, rgba)
    else:
        write_dds(path, w, h, rgba, pf, raw)
    return path


# ==========================================================================
# Materials
# ==========================================================================
def classify(name):
    n = name.lower()
    if re.search(r'norm|nrm|nmap|(^|_)n$', n):
        return "normal"
    if re.search(r'orm|rma|packed|(^|_)arm(_|$)', n):
        return "orm"
    if "rough" in n:
        return "rough"
    if "metal" in n:
        return "metal"
    if re.search(r'diff|albedo|basecolor|base_color|base|color|colour|(^|_)(d|bc|c)$', n):
        return "base"
    return None


def _param_name(item):
    if not isinstance(item, dict):
        return None
    info = item.get("ParameterInfo")
    if isinstance(info, dict) and info.get("Name"):
        return info["Name"]
    return item.get("ParameterName")


class Ctx:
    def __init__(self, mesh_path, content_root, texture_dir):
        self.roots = []
        if content_root and os.path.isdir(content_root):
            self.roots.append(content_root)
        d = os.path.dirname(os.path.abspath(mesh_path))
        self.mesh_dir = None
        self._name_index = None
        while True:
            self.roots.append(d)
            if self.mesh_dir is None:
                self.mesh_dir = d
            nd = os.path.dirname(d)
            if nd == d:
                break
            d = nd
        self.texture_dir = texture_dir if texture_dir and os.path.isdir(texture_dir) else ""
        self._tex_index = None
        self.pkg_cache = {}
        self.mat_cache = {}
        self.missing_textures = set()
        self.missing_parents = set()
        self.substituted = set()
        self.export_dir = ""
        self.export_format = "PNG"
        self.exported = {}
        self.flip_green = True

    @staticmethod
    def _rel(pkgpath):
        if pkgpath.startswith("/Game/"):
            return pkgpath[6:]
        return pkgpath.lstrip("/")

    def find_package_file(self, pkgpath):
        if not pkgpath or pkgpath.startswith(("/Engine/", "/Script/")):
            return None
        rel = self._rel(pkgpath).split("/")
        for root in self.roots:
            p = os.path.join(root, *rel) + ".uasset"
            if os.path.exists(p):
                return p
        return self._find_by_name(rel[-1])

    def _find_by_name(self, name):
        """Fallback when the asset isn't at its game path (files dumped into another folder,
        e.g. textures in Tex/Max01 instead of Tex/MaxBra01): match the file name under the
        Content folder / the mesh's folder."""
        if self._name_index is None:
            idx = {}
            seen = 0
            for base in [r for r in (self.roots[0] if self.roots else None, self.mesh_dir) if r]:
                for dp, _dn, fns in os.walk(base):
                    for fn in fns:
                        if fn.lower().endswith(".uasset"):
                            idx.setdefault(fn[:-7].lower(), os.path.join(dp, fn))
                    seen += len(fns)
                    if seen > 200000:
                        break
            self._name_index = idx
        return self._name_index.get(name.lower())

    def load_package(self, path):
        if path not in self.pkg_cache:
            try:
                self.pkg_cache[path] = Package(path)
            except Exception as e:
                print("[uasset] could not parse %s: %s" % (path, e))
                self.pkg_cache[path] = None
        return self.pkg_cache[path]

    def load_skeleton_asset(self, ref):
        """ref = pkg.resolve() dict of the mesh's Skeleton property -> reference skeleton or None"""
        if not ref or not ref.get("package"):
            return None
        f = self.find_package_file(ref["package"])
        pk = self.load_package(f) if f else None
        if not pk:
            return None
        try:
            return parse_skeleton_asset(pk)
        except Exception as e:
            print("[uasset] skeleton asset %s: %s" % (ref["package"], e))
            return None

    def material_params(self, pkgpath, objname=None, depth=0):
        path = self.find_package_file(pkgpath)
        if not path and depth == 0:
            # Outfit variants (MI_MaxBra01_Body) usually reuse the base character's material
            # (MI_Max01_Body); fall back to it when the variant file isn't in the Content folder.
            head, _, leaf = pkgpath.rpartition("/")
            alt = re.sub(r"(?i)(?<=[a-z])(Bra|Underwear|Towel|Pajamas?|Pyjamas?)(?=\d)", "", leaf)
            if alt != leaf:
                path = self.find_package_file(head + "/" + alt)
                if path:
                    self.substituted.add("%s -> %s" % (leaf, alt))
                    objname = alt
        if not path:
            return None
        pkg = self.load_package(path)
        if not pkg:
            return None
        want = objname or pkgpath.rsplit("/", 1)[-1]
        exp = None
        for e in pkg.exports:
            if pkg.class_name(e) in MATERIAL_CLASSES:
                if e["name"] == want:
                    exp = e
                    break
                exp = exp or e
        if exp is None:
            return None
        blob = pkg.export_blob(exp)
        props = read_tagged(pkg, Reader(blob), len(blob))
        out = {"tex": {}, "vec": {}, "scalar": {}, "static": {}, "shading": None, "root": None,
               "twosided": None, "blend": None, "clip": 0.3333}

        if pkg.class_name(exp) == "Material":
            out["root"] = exp["name"]
            # BlendMode / TwoSided are only written when they differ from the default (Opaque / False)
            out["blend"] = props["BlendMode"] if isinstance(props.get("BlendMode"), str) else "BLEND_Opaque"
            out["twosided"] = bool(props.get("TwoSided", False))
            if isinstance(props.get("OpacityMaskClipValue"), float):
                out["clip"] = props["OpacityMaskClipValue"]
            sm = props.get("ShadingModel")
            if isinstance(sm, str):
                out["shading"] = sm
            # cooked-with-editor-data Materials keep their expression graph: read parameter defaults
            for e2 in pkg.exports:
                c2 = pkg.class_name(e2)
                if not c2.startswith("MaterialExpression") or "Parameter" not in c2:
                    continue
                b2 = pkg.export_blob(e2)
                try:
                    pr = read_tagged(pkg, Reader(b2), len(b2))
                except Exception:
                    continue
                pname = pr.get("ParameterName")
                if not pname:
                    continue
                if c2.startswith("MaterialExpressionTextureSampleParameter"):
                    ref = pr.get("Texture")
                    res = pkg.resolve(ref) if isinstance(ref, int) else None
                    if res and res["kind"] == "import":
                        out["tex"][pname] = (res["name"], res["package"])
                elif c2 == "MaterialExpressionVectorParameter" and isinstance(pr.get("DefaultValue"), tuple):
                    out["vec"][pname] = pr["DefaultValue"]
                elif c2 == "MaterialExpressionScalarParameter" and isinstance(pr.get("DefaultValue"), float):
                    out["scalar"][pname] = pr["DefaultValue"]
                elif c2 == "MaterialExpressionStaticSwitchParameter":
                    out["static"][pname] = bool(pr.get("DefaultValue"))      # absent bool = False

        parent = props.get("Parent")
        if isinstance(parent, int) and depth < 6:
            pi = pkg.resolve(parent)
            if pi and pi["kind"] == "import" and pi["class"] in MATERIAL_CLASSES:
                if pi["class"] == "Material":
                    out["root"] = pi["name"]          # known even when the parent file isn't on disk
                po = self.material_params(pi["package"], pi["name"], depth + 1) if pi["package"] else None
                if po:
                    for k in ("tex", "vec", "scalar", "static"):
                        out[k].update(po[k])
                    out["shading"] = po["shading"] or out["shading"]
                    out["root"] = po["root"] or out["root"]
                    out["blend"] = po["blend"] or out["blend"]
                    out["clip"] = po["clip"]
                    if out["twosided"] is None:
                        out["twosided"] = po["twosided"]
                elif pi["class"] == "Material":
                    self.missing_parents.add(pi["name"])
        over = props.get("BasePropertyOverrides")
        if isinstance(over, dict):
            if isinstance(over.get("ShadingModel"), str):
                out["shading"] = over["ShadingModel"]
            if "TwoSided" in over:
                out["twosided"] = bool(over["TwoSided"])
            if isinstance(over.get("BlendMode"), str):
                out["blend"] = over["BlendMode"]
            if isinstance(over.get("OpacityMaskClipValue"), float):
                out["clip"] = over["OpacityMaskClipValue"]
        sp = props.get("StaticParameters")
        if isinstance(sp, dict):
            for it in sp.get("StaticSwitchParameters") or []:
                if isinstance(it, dict) and it.get("bOverride") and _param_name(it):
                    out["static"][_param_name(it)] = bool(it.get("Value"))

        for item in props.get("TextureParameterValues") or []:
            pname, ref = _param_name(item), item.get("ParameterValue") if isinstance(item, dict) else None
            res = pkg.resolve(ref) if isinstance(ref, int) else None
            if pname and res and res["kind"] == "import":
                out["tex"][pname] = (res["name"], res["package"])
        for item in props.get("VectorParameterValues") or []:
            pname = _param_name(item)
            val = item.get("ParameterValue") if isinstance(item, dict) else None
            if pname and isinstance(val, tuple) and len(val) == 4:
                out["vec"][pname] = val
        for item in props.get("ScalarParameterValues") or []:
            pname = _param_name(item)
            val = item.get("ParameterValue") if isinstance(item, dict) else None
            if pname and isinstance(val, float):
                out["scalar"][pname] = val

        if not out["tex"]:
            # fallback: any Texture import referenced as a raw int32 in the export
            ni = len(pkg.imports)
            seen = []
            for shift in range(4):
                n = (len(blob) - shift) // 4
                if n < 1:
                    continue
                a = np.frombuffer(blob, '<i4', n, shift)
                for v in a[(a < 0) & (a >= -ni)]:
                    imp = pkg.imports[-int(v) - 1]
                    if imp["class"] in ("Texture2D", "TextureCube", "VolumeTexture"):
                        key = (imp["name"], pkg.import_package(-int(v) - 1))
                        if key not in seen:
                            seen.append(key)
            for tname, tpkg in seen:
                out["tex"][tname] = (tname, tpkg)
        return out

    # -- images ------------------------------------------------------------
    def _build_tex_index(self):
        self._tex_index = {}
        if not self.texture_dir:
            return
        for dp, _, files in os.walk(self.texture_dir):
            for f in files:
                stem, ext = os.path.splitext(f)
                if ext.lower() in IMAGE_EXTS:
                    cur = self._tex_index.get(stem.lower())
                    if cur is None or IMAGE_EXTS.index(ext.lower()) < IMAGE_EXTS.index(os.path.splitext(cur)[1].lower()):
                        self._tex_index[stem.lower()] = os.path.join(dp, f)

    def find_image(self, tname, tpkg):
        if tpkg:
            rel = self._rel(tpkg).split("/")
            for root in self.roots:
                base = os.path.join(root, *rel)
                for ext in IMAGE_EXTS:
                    if os.path.exists(base + ext):
                        return base + ext
        if self._tex_index is None:
            self._build_tex_index()
        return self._tex_index.get(tname.lower())

    def decode_uasset_texture(self, tname, tpkg):
        f = self.find_package_file(tpkg) if tpkg else None
        if not f:
            return None
        pkg = self.load_package(f)
        if not pkg:
            return None
        try:
            res = decode_texture_package(pkg, f, with_raw=True)
        except Exception as e:
            print("[uasset] texture %s: %s" % (tname, e))
            return None
        if res is None:
            return None
        if self.export_dir:
            self.export_texture(tname, res)
        w, h, rgba = res[:3]
        img = bpy.data.images.new(tname, w, h, alpha=True)
        img.pixels.foreach_set((rgba[::-1].astype(np.float32) / 255.0).ravel())
        img.update()
        try:
            img.pack()
        except Exception:
            pass
        return img

    def export_texture(self, tname, res):
        if tname in self.exported:
            return
        try:
            self.exported[tname] = export_texture_file(self.export_dir, tname, res, self.export_format)
        except Exception as e:
            print("[uasset] could not export texture %s: %s" % (tname, e))

    def texture_flags(self, tpkg):
        """(sRGB, compression) as stored on the Texture2D asset. sRGB defaults to True when absent."""
        f = self.find_package_file(tpkg) if tpkg else None
        pk = self.load_package(f) if f else None
        exp = next((e for e in pk.exports if pk.class_name(e) == "Texture2D"), None) if pk else None
        if exp is None:
            return True, None
        try:
            b = pk.export_blob(exp)
            pr = read_tagged(pk, Reader(b), len(b))
        except Exception:
            return True, None
        return pr.get("SRGB", True) is not False, pr.get("CompressionSettings")

    def get_image(self, tname, tpkg, noncolor):
        """Image from an exported file or decoded from the texture .uasset; None if neither exists."""
        srgb, comp = self.texture_flags(tpkg)
        noncolor = noncolor or not srgb or str(comp).endswith(("TC_Normalmap", "TC_Masks"))
        path = self.find_image(tname, tpkg)
        if path:
            img = bpy.data.images.load(path, check_existing=True)
        else:
            img = bpy.data.images.get(tname) or self.decode_uasset_texture(tname, tpkg)
        if img is None:
            self.missing_textures.add(tname)
            return None
        if noncolor:
            try:
                img.colorspace_settings.name = 'Non-Color'
            except Exception:
                pass
        return img

    def load_image(self, tname, tpkg, noncolor):
        """Like get_image, but returns a named 4x4 placeholder when the texture is missing."""
        return self.get_image(tname, tpkg, noncolor) or bpy.data.images.new(tname, 4, 4)


def _tex_node(nt, ctx, tex, noncolor, loc, placeholder=True):
    """Image Texture node. With placeholder=False returns None when the texture can't be found, so a
    blank image never gets wired into a data input (a black 'normal map' wrecks the shading)."""
    img = ctx.load_image(tex[0], tex[1], noncolor) if placeholder else ctx.get_image(tex[0], tex[1], noncolor)
    if img is None:
        return None
    node = nt.nodes.new("ShaderNodeTexImage")
    node.image = img
    node.location = loc
    node.label = tex[0]
    return node


# ==========================================================================
# Game shader: the "Siren" eye (MM_Eye, shading model MSM_Eye)
#
# The cooked MM_Eye keeps its parameters and texture samples but NOT the nodes that connect them
# (Multiply / Lerp / Reroute / the Custom HLSL node are stripped when the game is cooked), so the
# original graph cannot be read back. This rebuilds the *look* from the game's own parameter
# values: both eyes use a planar UV centred on (0.5, 0.5); the iris map is a full-frame disc scaled
# about that centre by Iris Radius, the sclera map is sampled 1:1 (its clear centre = the cornea).
# The limbus darkening and pupil warp are approximations; every value is an editable node.
# ==========================================================================
def _feed(nt, sock, v):
    if v is None:
        return
    if isinstance(v, (int, float, tuple, list)):
        sock.default_value = v
    else:
        nt.links.new(v, sock)


def _col(v):
    if isinstance(v, (int, float)):
        return (v, v, v, 1.0)
    if isinstance(v, (tuple, list)) and len(v) == 3:
        return tuple(v) + (1.0,)
    return v


def _nmath(nt, op, a=None, b=None, clamp=False, loc=(0, 0)):
    n = nt.nodes.new("ShaderNodeMath")
    n.operation = op
    n.use_clamp = clamp
    n.location = loc
    _feed(nt, n.inputs[0], a)
    _feed(nt, n.inputs[1], b)
    return n.outputs[0]


def _nvec(nt, op, a, b=None, loc=(0, 0)):
    n = nt.nodes.new("ShaderNodeVectorMath")
    n.operation = op
    n.location = loc
    _feed(nt, n.inputs[0], a)
    if b is not None:
        if op == 'SCALE':
            _feed(nt, n.inputs["Scale"], b)
        else:
            _feed(nt, n.inputs[1], b)
    return n.outputs["Value"] if op == 'LENGTH' else n.outputs["Vector"]


def _nrange(nt, val, fmin, fmax, tmin, tmax, smooth=False, loc=(0, 0)):
    n = nt.nodes.new("ShaderNodeMapRange")
    n.interpolation_type = 'SMOOTHSTEP' if smooth else 'LINEAR'
    n.clamp = True
    n.location = loc
    for key, v in (("Value", val), ("From Min", fmin), ("From Max", fmax), ("To Min", tmin), ("To Max", tmax)):
        _feed(nt, n.inputs[key], v)
    return n.outputs["Result"]


def _nmix(nt, fac, a, b, loc=(0, 0)):
    """mix(a, b, fac) -> colour output. a / b may be sockets, floats or colour tuples."""
    try:
        n = nt.nodes.new("ShaderNodeMix")          # Blender 3.4+
        n.data_type = 'RGBA'
        ia, ib, res = n.inputs[6], n.inputs[7], n.outputs[2]
    except RuntimeError:
        n = nt.nodes.new("ShaderNodeMixRGB")       # 2.93 - 3.3
        ia, ib, res = n.inputs[1], n.inputs[2], n.outputs[0]
    n.location = loc
    _feed(nt, n.inputs[0], fac)
    _feed(nt, ia, _col(a))
    _feed(nt, ib, _col(b))
    return res


def _nvalue(nt, label, v, loc):
    n = nt.nodes.new("ShaderNodeValue")
    n.label = n.name = label
    n.outputs[0].default_value = float(v)
    n.location = loc
    return n.outputs[0]


def _expose(mat, sock):
    """Show a Value node in Material Properties > Custom Properties (a driver feeds the node), so the
    parameter can be changed without opening the Shader Editor."""
    try:
        node = sock.node
        key = node.label
        mat[key] = float(sock.default_value)
        fc = sock.driver_add("default_value")
        fc.driver.type = 'AVERAGE'
        var = fc.driver.variables.new()
        var.type = 'SINGLE_PROP'
        var.targets[0].id_type = 'MATERIAL'
        var.targets[0].id = mat
        var.targets[0].data_path = '["%s"]' % key
    except Exception as ex:                      # cosmetic feature: never break the import
        print("could not expose %s: %s" % (getattr(sock.node, "label", "?"), ex))


def _nrgb(nt, label, rgba, loc):
    n = nt.nodes.new("ShaderNodeRGB")
    n.label = n.name = label
    n.outputs[0].default_value = _col(tuple(rgba))
    n.location = loc
    return n.outputs[0]


def _nimage(nt, ctx, tex, noncolor, vec, loc, alpha=False, extend='REPEAT'):
    """Image Texture node -> Color output (or (Color, Alpha) with alpha=True); None if missing."""
    img = ctx.get_image(tex[0], tex[1], noncolor) if tex else None
    if img is None:
        return None
    n = nt.nodes.new("ShaderNodeTexImage")
    n.image, n.label, n.location = img, tex[0], loc
    n.extension = extend        # UE textures wrap by default; meshes tile UVs far outside 0-1 (hair, knit)
    nt.links.new(vec, n.inputs["Vector"])
    return (n.outputs["Color"], n.outputs["Alpha"]) if alpha else n.outputs["Color"]


def _bsdf_in(bsdf, *names):
    for nm in names:
        if nm in bsdf.inputs:
            return bsdf.inputs[nm]
    return None


def _pick(params, kind, names, default):
    """Parameter lookup by exact (case/space-insensitive) name, tolerant of the game's own typos."""
    table = {k.strip().lower(): v for k, v in params[kind].items()}
    for nm in names:
        if nm.lower() in table:
            return table[nm.lower()]
    return default


def build_eye_material(ctx, mat, params):
    nt = mat.node_tree
    nt.nodes.clear()
    S = lambda names, d: _pick(params, "scalar", names if isinstance(names, tuple) else (names,), d)
    V = lambda names, d: _pick(params, "vec", names if isinstance(names, tuple) else (names,), d)
    tex = lambda *names: next((params["tex"][k] for k in names if k in params["tex"]), None)

    out = nt.nodes.new("ShaderNodeOutputMaterial")
    out.location = (1900, 0)
    bsdf = nt.nodes.new("ShaderNodeBsdfPrincipled")
    bsdf.location = (1600, 0)
    nt.links.new(bsdf.outputs["BSDF"], out.inputs["Surface"])

    # --- parameters (labelled value nodes, editable in the node editor) ----------------
    y = 900
    iris_r = _nvalue(nt, "Iris Radius", S("Iris Radius", 0.15), (-1500, y))
    iris_s = _nvalue(nt, "Iris Scale", S("Iris Scale", 1.0), (-1500, y - 90))
    pupil = _nvalue(nt, "Pupil Scale", S("Pupil Scale", 1.0), (-1500, y - 180))
    iris_b = _nvalue(nt, "Iris Brightness", S("Iris Brightness", 1.0), (-1500, y - 270))
    lim_f = _nvalue(nt, "Limbus Falloff", S("Limbus Falloff", 8.0), (-1500, y - 360))
    lim_s = _nvalue(nt, "Limbus Scale", S("Limbus Scale", 2.0), (-1500, y - 450))
    iris_ro = _nvalue(nt, "Iris Roughness", S("Iris Roughness", 0.1), (-1500, y - 540))
    iris_sp = _nvalue(nt, "Iris Specularity", S("Iris Specularity", 0.3), (-1500, y - 630))
    for _s in (iris_r, iris_s, pupil, iris_b):
        _expose(mat, _s)
    scl_b = _nvalue(nt, "Sclera Brightness", S("Sclera Brightness", 1.0), (-1500, -100))
    scl_ro = _nvalue(nt, "Sclera Roughness", S(("Sclera Rougness", "Sclera Roughness"), 0.1), (-1500, -190))
    scl_sp = _nvalue(nt, "Sclera Specularity", S("Sclera Specularity", 0.3), (-1500, -280))
    veins = _nvalue(nt, "Veins Weight", S("Veins Weight", 1.0), (-1500, -370))
    sh_r = _nvalue(nt, "Sclera Shadow Radius", S("Sclera Shadow Radius", 0.4), (-1500, -460))
    sh_h = _nvalue(nt, "Sclera Shadow Hardness", S("Sclera Shadow Hardness", 0.3), (-1500, -550))
    scl_c = _nrgb(nt, "Sclera Color", V("Sclera Color", (1, 1, 1, 1))[:3], (-1500, -650))
    sh_c = _nrgb(nt, "Sclera Shadow Color", V("Sclera Shadow Color", (0.2, 0.08, 0.03, 1))[:3], (-1500, -740))

    # --- eye-local coordinates: c = UV - centre, dist = |c| -----------------------------
    tc = nt.nodes.new("ShaderNodeTexCoord")
    tc.location = (-1300, 300)
    c = _nvec(nt, 'SUBTRACT', tc.outputs["UV"], (0.5, 0.5, 0.0), (-1100, 300))
    dist = _nvec(nt, 'LENGTH', c, None, (-900, 300))

    # --- iris: texture coordinates scaled about the centre, pupil warped -----------------
    two_rs = _nmath(nt, 'MULTIPLY', _nmath(nt, 'MULTIPLY', iris_r, iris_s, loc=(-1100, 700)), 2.0, loc=(-900, 700))
    r_tex = _nmath(nt, 'DIVIDE', dist, two_rs, loc=(-700, 700))
    edge = _nrange(nt, r_tex, 0.2, 0.5, 0.0, 1.0, smooth=True, loc=(-500, 700))
    inv_s = _nmath(nt, 'DIVIDE', 1.0, pupil, loc=(-700, 620))                 # pupil radius = texture pupil x Pupil Scale
    warp = _nmath(nt, 'ADD', _nmath(nt, 'MULTIPLY', inv_s, _nmath(nt, 'SUBTRACT', 1.0, edge, loc=(-300, 620)),
                                    loc=(-100, 620)), edge, loc=(100, 620))
    fac = _nmath(nt, 'DIVIDE', warp, two_rs, loc=(300, 620))
    iris_uv = _nvec(nt, 'ADD', _nvec(nt, 'SCALE', c, fac, (500, 620)), (0.5, 0.5, 0.0), (700, 620))
    iris_tex = _nimage(nt, ctx, tex("Iris Base Color Map"), False, iris_uv, (900, 700), extend='EXTEND')
    if iris_tex is None:
        iris_tex = _nrgb(nt, "Iris Color (texture missing)", (0.12, 0.14, 0.16), (900, 700))
    rn = _nmath(nt, 'DIVIDE', dist, iris_r, loc=(-700, 480))
    limb = _nmath(nt, 'MULTIPLY', _nmath(nt, 'POWER', rn, lim_f, clamp=True, loc=(-500, 480)),
                  _nmath(nt, 'MULTIPLY', lim_s, 0.25, loc=(-500, 400)), loc=(-300, 480))
    bright = _nmath(nt, 'MULTIPLY', iris_b, _nmath(nt, 'SUBTRACT', 1.0, limb, clamp=True, loc=(-100, 480)),
                    loc=(100, 480))
    iris_col = _nvec(nt, 'SCALE', iris_tex, bright, (1100, 600))
    iris_mask = _nrange(nt, dist, _nmath(nt, 'MULTIPLY', iris_r, 0.96, loc=(-500, 240)), iris_r, 1.0, 0.0,
                        loc=(-300, 240))

    # --- sclera: map sampled 1:1, vein strength, tint, eye-socket shadow ------------------
    scl_tex = _nimage(nt, ctx, tex("Sclera Base Color Map"), False, tc.outputs["UV"], (-300, -100), extend='EXTEND')
    if scl_tex is None:
        scl_tex = _nrgb(nt, "Sclera Color (texture missing)", (0.85, 0.85, 0.85), (-300, -100))
    scl = _nmix(nt, veins, (0.85, 0.85, 0.85), scl_tex, (0, -100))
    scl = _nvec(nt, 'SCALE', _nvec(nt, 'MULTIPLY', scl, scl_c, (200, -100)), scl_b, (400, -100))
    shadow = _nrange(nt, dist, _nmath(nt, 'MULTIPLY', sh_r, _nmath(nt, 'SUBTRACT', 1.0, sh_h, loc=(0, -300)),
                                      loc=(200, -300)), sh_r, 0.0, 1.0, loc=(400, -300))
    scl = _nmix(nt, shadow, scl, _nvec(nt, 'MULTIPLY', scl, sh_c, (600, -200)), (800, -100))

    # --- combine ---------------------------------------------------------------------------
    base = _nmix(nt, iris_mask, scl, iris_col, (1300, 300))
    nt.links.new(base, bsdf.inputs["Base Color"])
    nt.links.new(_nmix(nt, iris_mask, scl_ro, iris_ro, (1300, 100)), bsdf.inputs["Roughness"])
    spec = _bsdf_in(bsdf, "Specular", "Specular IOR Level")
    if spec is not None:
        nt.links.new(_nmix(nt, iris_mask, scl_sp, iris_sp, (1300, -50)), spec)

    # --- wet-surface normal map: tiled about the centre, almost flattened by "Flatten Normal" --
    wet = tex("Normal Map", "Wet Normal Map")
    if wet is not None:
        nuv = _nvec(nt, 'ADD', _nvec(nt, 'SCALE', c, _nvalue(nt, "Normal UV Scale", S("Normal UV Scale", 1.0),
                                                              (-1500, -840)), (-300, -600)),
                    (0.5, 0.5, 0.0), (-100, -600))
        ntex = _nimage(nt, ctx, wet, True, nuv, (100, -600), extend='EXTEND')
        if ntex is not None:
            nm = nt.nodes.new("ShaderNodeNormalMap")
            nm.location = (700, -600)
            _feed(nt, nm.inputs["Strength"], _nmath(nt, 'SUBTRACT', 1.0,
                  _nvalue(nt, "Flatten Normal", S("Flatten Normal", 0.9), (-1500, -930)), clamp=True,
                  loc=(500, -700)))
            if ctx.flip_green:
                ntex = _nvec(nt, 'ADD', _nvec(nt, 'MULTIPLY', ntex, (1.0, -1.0, 1.0), (300, -700)),
                             (0.0, 1.0, 0.0), (500, -800))
            nt.links.new(ntex, nm.inputs["Color"])
            nt.links.new(nm.outputs["Normal"], bsdf.inputs["Normal"])
    return mat


# ==========================================================================
# Game shaders for the other material families (all cooked graphs are stripped, so these are
# parameter-driven approximations; see FORMAT_NOTES.md). Texture channel packing is ASSUMED from
# the parameter names and is exposed as labelled nodes so it can be rewired.
# ==========================================================================
def _new_bsdf(nt):
    nt.nodes.clear()
    out = nt.nodes.new("ShaderNodeOutputMaterial")
    out.location = (1500, 0)
    bsdf = nt.nodes.new("ShaderNodeBsdfPrincipled")
    bsdf.location = (1200, 0)
    nt.links.new(bsdf.outputs["BSDF"], out.inputs["Surface"])
    return bsdf


def _nsep(nt, color, loc):
    """Split a colour into (R, G, B) sockets (2.93 SeparateRGB / 3.x+ SeparateColor)."""
    try:
        n = nt.nodes.new("ShaderNodeSeparateColor")
    except RuntimeError:
        n = nt.nodes.new("ShaderNodeSeparateRGB")
    n.location = loc
    nt.links.new(color, n.inputs[0])
    return n.outputs[0], n.outputs[1], n.outputs[2]


def _nnormal(nt, ctx, color, strength, bsdf, loc):
    """Tangent-space normal map -> BSDF. Unreal stores DirectX-style normals (green up = -Y)."""
    if ctx.flip_green:
        color = _nvec(nt, 'ADD', _nvec(nt, 'MULTIPLY', color, (1.0, -1.0, 1.0), (loc[0], loc[1])),
                      (0.0, 1.0, 0.0), (loc[0] + 180, loc[1]))
    nm = nt.nodes.new("ShaderNodeNormalMap")
    nm.location = (loc[0] + 360, loc[1])
    _feed(nt, nm.inputs["Strength"], strength)
    nt.links.new(color, nm.inputs["Color"])
    nt.links.new(nm.outputs["Normal"], bsdf.inputs["Normal"])


def _sw(params, name, default=True):
    """Static switch value (MI override, else the parent's default, else `default`)."""
    return params["static"].get(name, default)


def _lookup(params):
    S = lambda n, d: _pick(params, "scalar", (n,) if isinstance(n, str) else n, d)
    V = lambda n, d: _pick(params, "vec", (n,) if isinstance(n, str) else n, d)
    def T(*names):                       # case-insensitive like UE names; later (override) entries win
        table = {k.strip().lower(): v for k, v in params["tex"].items()}
        return next((table[n.lower()] for n in names if n.lower() in table), None)
    return S, V, T


def build_cloth_material(ctx, mat, params):
    """MM_CharacterBody / MSM_Cloth: Base Color + Mask (metallic, roughness, occlusion) + Normal."""
    nt = mat.node_tree
    bsdf = _new_bsdf(nt)
    S, V, T = _lookup(params)
    tc = nt.nodes.new("ShaderNodeTexCoord")
    tc.location = (-1000, 200)
    uv = tc.outputs["UV"]

    base = None
    if _sw(params, "Use Base Color Map"):
        base = _nimage(nt, ctx, T("Base Color Texture"), False, uv, (-700, 400))

    mask = _nimage(nt, ctx, T("Mask Texture"), True, uv, (-700, 0))
    if mask is not None:
        r, g, b = _nsep(nt, mask, (-420, 0))                 # ASSUMED packing: R metallic, G roughness, B AO
        if _sw(params, "Use Metallic Map"):
            nt.links.new(_nmath(nt, 'POWER', r, _nvalue(nt, "Metallic Power", S("Metallic Power", 1.0),
                                                        (-420, 160)), clamp=True, loc=(-200, 160)),
                         bsdf.inputs["Metallic"])
        if _sw(params, "Use Roughness Map"):
            nt.links.new(_nmath(nt, 'POWER', g, _nvalue(nt, "Roughness Power", S("Roughness Power", 1.0),
                                                        (-420, -160)), clamp=True, loc=(-200, -160)),
                         bsdf.inputs["Roughness"])
        if _sw(params, "Use Occlusion Map") and base is not None:
            occ = _nmath(nt, 'POWER', b, _nvalue(nt, "Occlusion Power", S("Occlusion Power", 1.0),
                                                 (-420, -320)), clamp=True, loc=(-200, -320))
            base = _nvec(nt, 'MULTIPLY', base, occ, (100, 300))   # baked AO into the colour
    if base is not None:
        nt.links.new(base, bsdf.inputs["Base Color"])

    if _sw(params, "Use Normal Map"):
        nrm = _nimage(nt, ctx, T("Normal Texture"), True, uv, (-700, -500))
        if nrm is not None:
            _nnormal(nt, ctx, nrm, _nvalue(nt, "Normal Power", S("Normal Power", 1.0), (-420, -520)),
                     bsdf, (-200, -500))
    # MSM_Cloth: nearest Principled analogue is a soft sheen
    for names, val in ((("Sheen", "Sheen Weight"), 0.5), (("Sheen Tint",), 0.5)):
        sk = _bsdf_in(bsdf, *names)
        if sk is not None and sk.type == 'VALUE':       # Sheen Tint is a colour socket in 4.x+
            sk.default_value = val
    return mat


def build_skin_material(ctx, mat, params):
    """MM_Skin / MM_SkinWithWrinkles_Hero, MSM_PreintegratedSkin (skin, head, teeth)."""
    nt = mat.node_tree
    bsdf = _new_bsdf(nt)
    S, V, T = _lookup(params)
    tc = nt.nodes.new("ShaderNodeTexCoord")
    tc.location = (-1000, 200)
    uv = tc.outputs["UV"]

    base = _nimage(nt, ctx, T("Base Color Map"), False, uv, (-700, 500))
    if base is None:
        base = _nrgb(nt, "Base Color (texture missing)", (0.55, 0.38, 0.3), (-700, 500))
    # MM_SkinWithWrinkles_Hero_AltDiffuse: DiffuseMap_Selector blends in alternate base / SRS / normal maps
    sel_v = S("DiffuseMap_Selector", 0.0)
    sel = _nvalue(nt, "DiffuseMap_Selector", sel_v, (-950, 600)) if sel_v > 0.0 else None
    if sel is not None:
        alt = _nimage(nt, ctx, T("Diffusemap_Alternate"), False, uv, (-700, 700))
        if alt is not None:
            base = _nmix(nt, sel, base, alt, (-500, 600))
    tint = V("Skin Color Tint", None)
    if tint is not None:
        base = _nvec(nt, 'MULTIPLY', base, _nrgb(nt, "Skin Color Tint", tint[:3], (-700, 700)), (-400, 500))
    if _sw(params, "Enable Texture Adj. on BC", False):
        # brightness / saturation adjustments (saturation treated as a multiplier: 1 = unchanged)
        bri = S("Base Color Brightness", 1.0)
        if abs(bri - 1.0) > 1e-6:
            base = _nvec(nt, 'SCALE', base, _nvalue(nt, "Base Color Brightness", bri, (-400, 700)), (-200, 500))
        if "Base Color Saturation" in params["scalar"]:
            hs = nt.nodes.new("ShaderNodeHueSaturation")
            hs.location = (0, 500)
            # the parameter is a desaturation amount: 0 (as on MI_MaxBra01_Skin, whose skin is coloured
            # in-game) leaves the colour untouched, 1 would be fully grey
            sat = max(0.0, 1.0 - params["scalar"]["Base Color Saturation"])
            _feed(nt, hs.inputs["Saturation"], _nvalue(nt, "Saturation (1 - Desaturation)", sat, (-200, 650)))
            nt.links.new(base, hs.inputs["Color"])
            base = hs.outputs["Color"]
    if _sw(params, "Use AO Map", False):
        ao = _nimage(nt, ctx, T("AO Map"), True, uv, (-700, 150))
        if ao is not None:
            base = _nvec(nt, 'MULTIPLY', base, ao, (200, 450))      # baked AO into the colour
    fw = S("Flush Weight", 0.0)                                      # head blush; 0 in this character
    if fw > 0.0 and V("Flush Color", None) is not None:
        fc = _nvec(nt, 'SCALE', _nrgb(nt, "Flush Color", V("Flush Color", None)[:3], (0, 750)),
                   _nvalue(nt, "Flush Intensity", S("Flush Intensity", 1.0), (0, 650)), (200, 700))
        base = _nmix(nt, _nvalue(nt, "Flush Weight", fw, (200, 600)), base,
                     _nvec(nt, 'MULTIPLY', base, fc, (400, 650)), (600, 500))
    nt.links.new(base, bsdf.inputs["Base Color"])
    sc = _bsdf_in(bsdf, "Subsurface Color")
    if sc is not None:
        nt.links.new(base, sc)

    mask = _nimage(nt, ctx, T("Spec/Rough/SS Mask Map"), True, uv, (-700, -100))
    if mask is not None and sel is not None:
        alt = _nimage(nt, ctx, T("SRSMap_Alternate"), True, uv, (-700, -250))
        if alt is not None:
            mask = _nmix(nt, sel, mask, alt, (-560, -100))
    if mask is not None:
        r, g, b = _nsep(nt, mask, (-420, -100))             # ASSUMED packing: R specular, G roughness, B SS
        spec = _bsdf_in(bsdf, "Specular", "Specular IOR Level")
        if _sw(params, "Use Specular Map") and spec is not None:
            nt.links.new(r, spec)
        if _sw(params, "Use Roughness Map"):
            nt.links.new(g, bsdf.inputs["Roughness"])
        sss = _bsdf_in(bsdf, "Subsurface", "Subsurface Weight")
        if _sw(params, "Use SSValue Map") and sss is not None:
            strength = _nvalue(nt, "Subsurface Strength (editable)", 0.1, (-420, -300))
            ss = _nmath(nt, 'MULTIPLY', b, strength, loc=(-200, -300))
            if "SSValue" in params["scalar"]:
                ss = _nmath(nt, 'MULTIPLY', ss, _nvalue(nt, "SSValue", params["scalar"]["SSValue"], (-420, -400)),
                            loc=(-200, -400))
            nt.links.new(ss, sss)

    if _sw(params, "Use Normal Map", True):
        nrm = _nimage(nt, ctx, T("Base Normal Map", "Normal Texture"), True, uv, (-700, -600))
        if nrm is not None and sel is not None:
            alt = _nimage(nt, ctx, T("Normalmap_Alternate"), True, uv, (-700, -750))
            if alt is not None:
                nrm = _nmix(nt, sel, nrm, alt, (-560, -600))
        if nrm is not None:
            _nnormal(nt, ctx, nrm, _nvalue(nt, "Normal Power", S("Normal Power", 1.0), (-420, -620)),
                     bsdf, (-200, -600))
    return mat


def _apply_blend(mat, nt, bsdf, params, alpha, scale=None):
    """Opacity for Masked / Translucent parent materials (Opaque ones ignore alpha entirely)."""
    mode = params.get("blend")
    if alpha is None or mode not in ("BLEND_Masked", "BLEND_Translucent"):
        return
    if scale is not None:
        alpha = _nmath(nt, 'MULTIPLY', alpha, scale, clamp=True, loc=(-100, -420))
    if mode == "BLEND_Masked":
        alpha = _nmath(nt, 'GREATER_THAN', alpha,
                       _nvalue(nt, "Opacity Mask Clip", params.get("clip", 0.3333), (-100, -520)), loc=(100, -420))
    nt.links.new(alpha, bsdf.inputs["Alpha"])
    for attr in ("blend_method", "shadow_method"):          # removed in Blender 4.2+ (EEVEE Next), harmless there
        try:
            setattr(mat, attr, 'HASHED')
        except (AttributeError, TypeError):
            pass


def build_hair_material(ctx, mat, params):
    """MM_Hair / MSM_Hair. The parent material is Opaque (no BlendMode, no opacity input survives the cook),
    so hair is solid geometry: no alpha cut-out."""
    nt = mat.node_tree
    bsdf = _new_bsdf(nt)
    S, V, T = _lookup(params)
    tc = nt.nodes.new("ShaderNodeTexCoord")
    tc.location = (-1000, 200)
    uv = tc.outputs["UV"]
    base = _nimage(nt, ctx, T("Base Color Map"), False, uv, (-700, 300)) if _sw(params, "Use Base Color Map", False) \
        else None
    if base is None:
        # no base map: root -> tip tint gradient along V (direction not verified)
        root, tip = V("Root Color Tint", (0.05, 0.03, 0.02, 1)), V("Tip Color Tint", (0.2, 0.06, 0.02, 1))
        sepxyz = nt.nodes.new("ShaderNodeSeparateXYZ")
        sepxyz.location = (-800, 0)
        nt.links.new(uv, sepxyz.inputs[0])
        base = _nmix(nt, sepxyz.outputs["Y"], _nrgb(nt, "Root Color Tint", root[:3], (-800, -150)),
                     _nrgb(nt, "Tip Color Tint", tip[:3], (-800, -250)), (-500, 0))
    desat = S("Desat", 0.0)
    if desat > 0.0005:
        hs = nt.nodes.new("ShaderNodeHueSaturation")
        hs.location = (-250, 300)
        _feed(nt, hs.inputs["Saturation"], _nvalue(nt, "Saturation (1 - Desat)", 1.0 - desat, (-500, 200)))
        nt.links.new(base, hs.inputs["Color"])
        base = hs.outputs["Color"]
    nt.links.new(base, bsdf.inputs["Base Color"])

    rmin, rmax = S("Roughness (Min)", 0.38), S("Roughness (Max)", 1.0)
    rmap = _nimage(nt, ctx, T("Roughness Map"), True, uv, (-700, -300)) if _sw(params, "Use Roughness Map", False) \
        else None
    if rmap is not None:                         # roughness map blends between Min and Max
        nt.links.new(_nmix(nt, rmap, rmin, rmax, (-250, -300)), bsdf.inputs["Roughness"])
    else:
        bsdf.inputs["Roughness"].default_value = 0.5 * (rmin + rmax)
    spec = _bsdf_in(bsdf, "Specular", "Specular IOR Level")
    if spec is not None:                         # parameter default 0.5 == Blender default 0.5
        spec.default_value = min(max(S("Specular Weight", 0.5), 0.0), 1.0)
    w2 = S("Second Specular Weight", 0.0)        # second lobe -> clearcoat (0.25 scale is my choice)
    cw, cr = _bsdf_in(bsdf, "Clearcoat", "Coat Weight"), _bsdf_in(bsdf, "Clearcoat Roughness", "Coat Roughness")
    if cw is not None and w2 > 0:
        cw.default_value = min(w2 * 0.25, 1.0)
        if cr is not None:
            cr.default_value = S("Second Specular Roughness", 0.38)
    an = _bsdf_in(bsdf, "Anisotropic")
    if an is not None:
        an.default_value = 0.6
    return mat


def build_eyelash_material(ctx, mat, params):
    """MM_Eyelash: BLEND_Masked, two-sided; Base Color Map is a BCA texture (colour + alpha)."""
    nt = mat.node_tree
    bsdf = _new_bsdf(nt)
    S, V, T = _lookup(params)
    tc = nt.nodes.new("ShaderNodeTexCoord")
    tc.location = (-1000, 200)
    tint = V("Base Color Tint", (1, 1, 1, 1))
    got = _nimage(nt, ctx, T("Base Color Map"), False, tc.outputs["UV"], (-700, 200), alpha=True)
    if got is None:
        bsdf.inputs["Base Color"].default_value = _col(tuple(tint[:3]))
        return mat
    col, alpha = got
    nt.links.new(_nvec(nt, 'MULTIPLY', col, _nrgb(nt, "Base Color Tint", tint[:3], (-700, 450)), (-400, 200)),
                 bsdf.inputs["Base Color"])
    _apply_blend(mat, nt, bsdf, params, alpha, _nvalue(nt, "Opacity Scale", S("Opacity Scale", 1.0), (-400, -420)))
    return mat


def build_eyeshadow_material(ctx, mat, params):
    """MM_EyeShadow: BLEND_Translucent with a single 'DiffuseTexture' (alpha assumed to be opacity)."""
    nt = mat.node_tree
    bsdf = _new_bsdf(nt)
    S, V, T = _lookup(params)
    tc = nt.nodes.new("ShaderNodeTexCoord")
    tc.location = (-1000, 200)
    got = _nimage(nt, ctx, T("DiffuseTexture"), False, tc.outputs["UV"], (-700, 200), alpha=True)
    if got is not None:
        nt.links.new(got[0], bsdf.inputs["Base Color"])
        _apply_blend(mat, nt, bsdf, params, got[1])
    return mat


def build_glass_material(ctx, mat, params):
    """Additive translucent glass (MM_Translucent_Eyeglass): transparent + additive colour + a faint
    fresnel reflection. The parent material was not available; this follows the instance's parameters."""
    nt = mat.node_tree
    nt.nodes.clear()
    S, V, T = _lookup(params)
    out = nt.nodes.new("ShaderNodeOutputMaterial")
    out.location = (1200, 0)
    tc = nt.nodes.new("ShaderNodeTexCoord")
    tc.location = (-1000, 200)
    tint = V("Base Color Tint", (1, 1, 1, 1))
    col = _nimage(nt, ctx, T("Base Color Texture"), False, tc.outputs["UV"], (-700, 300))
    tintn = _nrgb(nt, "Base Color Tint", tint[:3], (-700, 100))
    col = _nvec(nt, 'MULTIPLY', col, tintn, (-400, 250)) if col is not None else tintn
    em = nt.nodes.new("ShaderNodeEmission")
    em.location = (-100, 250)
    nt.links.new(col, em.inputs["Color"])
    tr = nt.nodes.new("ShaderNodeBsdfTransparent")
    tr.location = (-100, 50)
    try:
        gl = nt.nodes.new("ShaderNodeBsdfGlossy")
    except RuntimeError:
        gl = nt.nodes.new("ShaderNodeBsdfAnisotropic")
    gl.location = (-100, -150)
    gl.inputs["Roughness"].default_value = S("Roughness Value", 0.0)
    lw = nt.nodes.new("ShaderNodeLayerWeight")
    lw.location = (-700, -300)
    fac = _nmath(nt, 'MULTIPLY', _nmath(nt, 'POWER', lw.outputs["Fresnel"],
                                        _nvalue(nt, "Spec Fresnel Exp", S("Spec Fresnel Exp", 1.0), (-500, -400)),
                                        loc=(-300, -300)),
                 _nvalue(nt, "Spec Fresnel Gain x0.1", 0.1 * S("Spec Fresnel Gain", 1.0), (-500, -500)),
                 clamp=True, loc=(-100, -300))
    mix = nt.nodes.new("ShaderNodeMixShader")
    mix.location = (250, 0)
    nt.links.new(fac, mix.inputs[0])
    nt.links.new(tr.outputs[0], mix.inputs[1])
    nt.links.new(gl.outputs[0], mix.inputs[2])
    add = nt.nodes.new("ShaderNodeAddShader")
    add.location = (600, 100)
    nt.links.new(mix.outputs[0], add.inputs[0])
    nt.links.new(em.outputs[0], add.inputs[1])
    nt.links.new(add.outputs[0], out.inputs["Surface"])
    for attr in ("blend_method", "shadow_method"):
        try:
            setattr(mat, attr, 'BLEND' if attr == "blend_method" else 'NONE')
        except (AttributeError, TypeError):
            pass
    return mat


_FAMILY_BY_SHADING = {"MSM_Eye": "eye", "MSM_Hair": "hair", "MSM_PreintegratedSkin": "skin", "MSM_Cloth": "cloth"}
_FAMILY_BY_ROOT = {"mm_eye": "eye", "mm_hair": "hair", "mm_skin": "skin", "mm_skinwithwrinkles_hero": "skin",
                   "mm_skinwithwrinkles_hero_altdiffuse": "skin", "mm_characterbody": "cloth",
                   "mm_eyelash": "eyelash", "mm_eyeshadow": "eyeshadow", "mm_translucent_eyeglass": "glass"}


def build_unlit_material(ctx, mat, params):
    """Texture-less MSM_Unlit base Materials (CH_NPC_Void): used to blank out geometry the scene doesn't
    show (e.g. the bag on CH_S_MaxDarkRoom01), so it is built as a fully transparent surface. The cooked
    file doesn't keep the Emissive Color constant, so a visible colour can't be recovered anyway."""
    nt = mat.node_tree
    nt.nodes.clear()
    tr = nt.nodes.new("ShaderNodeBsdfTransparent")
    out = nt.nodes.new("ShaderNodeOutputMaterial")
    out.location = (250, 0)
    nt.links.new(tr.outputs["BSDF"], out.inputs["Surface"])
    mat["ue_void_material"] = True
    for attr, val in (("surface_render_method", "BLENDED"), ("blend_method", "BLEND"), ("shadow_method", "NONE")):
        try:
            setattr(mat, attr, val)
        except Exception:
            pass
    if params.get("twosided") is not None:
        mat.use_backface_culling = not params["twosided"]
    return mat


def material_family(params):
    if params.get("shading") == "MSM_Unlit" and not params.get("tex") and params.get("blend") != "BLEND_Additive":
        return "unlit"
    if "Iris Base Color Map" in params["tex"]:
        return "eye"
    root = (params.get("root") or "").lower()
    if root in ("mm_eyelash", "mm_eyeshadow", "mm_translucent_eyeglass") or params.get("blend") == "BLEND_Additive":
        return _FAMILY_BY_ROOT.get(root, "glass")
    fam = _FAMILY_BY_SHADING.get(params.get("shading") or "")
    return fam or _FAMILY_BY_ROOT.get(root)


def build_material(ctx, name, params):
    mat = bpy.data.materials.new(name)
    mat.use_nodes = True
    nt = mat.node_tree
    bsdf = nt.nodes.get("Principled BSDF")
    if bsdf is None:
        return mat
    if not params:
        return mat
    builder = {"eye": build_eye_material, "hair": build_hair_material, "skin": build_skin_material,
               "cloth": build_cloth_material, "eyelash": build_eyelash_material,
               "eyeshadow": build_eyeshadow_material, "glass": build_glass_material,
               "unlit": build_unlit_material}.get(material_family(params))
    if builder is not None:
        try:
            built = builder(ctx, mat, params)
            if params.get("twosided") is not None:
                mat.use_backface_culling = not params["twosided"]
            return built
        except Exception:
            import traceback
            traceback.print_exc()          # fall through to the generic mapping below
            nt.nodes.clear()
            bsdf = nt.nodes.new("ShaderNodeBsdfPrincipled")
            out_n = nt.nodes.new("ShaderNodeOutputMaterial")
            nt.links.new(bsdf.outputs["BSDF"], out_n.inputs["Surface"])

    roles = {}
    # prefer character-specific textures over shared defaults ("DefaultTextures", /Engine/)
    ordered = sorted(params["tex"].items(),
                     key=lambda kv: bool(kv[1][1]) and ("DefaultTextures" in kv[1][1] or kv[1][1].startswith("/Engine/")))
    for pname, tex in ordered:
        role = classify(pname) or classify(tex[0])
        if role and role not in roles:
            roles[role] = tex
    if "base" not in roles:
        for pname, tex in ordered:
            if classify(pname) is None and classify(tex[0]) is None:
                roles["base"] = tex
                break

    x = -600
    if "base" in roles:
        n = _tex_node(nt, ctx, roles["base"], False, (x, 300))
        nt.links.new(n.outputs["Color"], bsdf.inputs["Base Color"])
    else:
        for pname, val in params["vec"].items():
            if re.search(r'color|colour|tint|base', pname.lower()):
                bsdf.inputs["Base Color"].default_value = (val[0], val[1], val[2], 1.0)
                break

    if "normal" in roles:
        n = _tex_node(nt, ctx, roles["normal"], True, (x, -300), placeholder=False)
        if n is not None:
            nm = nt.nodes.new("ShaderNodeNormalMap")
            nm.location = (x + 300, -300)
            nt.links.new(n.outputs["Color"], nm.inputs["Color"])
            nt.links.new(nm.outputs["Normal"], bsdf.inputs["Normal"])

    if "orm" in roles:
        n = _tex_node(nt, ctx, roles["orm"], True, (x, 0), placeholder=False)
        if n is not None:
            try:
                sep = nt.nodes.new("ShaderNodeSeparateColor")
            except RuntimeError:
                sep = nt.nodes.new("ShaderNodeSeparateRGB")
            sep.location = (x + 300, 0)
            nt.links.new(n.outputs["Color"], sep.inputs[0])
            nt.links.new(sep.outputs[1], bsdf.inputs["Roughness"])
            nt.links.new(sep.outputs[2], bsdf.inputs["Metallic"])
    else:
        if "rough" in roles:
            n = _tex_node(nt, ctx, roles["rough"], True, (x, 0), placeholder=False)
            if n is not None:
                nt.links.new(n.outputs["Color"], bsdf.inputs["Roughness"])
        if "metal" in roles:
            n = _tex_node(nt, ctx, roles["metal"], True, (x, -150), placeholder=False)
            if n is not None:
                nt.links.new(n.outputs["Color"], bsdf.inputs["Metallic"])
    return mat


def _bag_material_ref(ctx, pkg, slots):
    """Character key (e.g. Max01) from the sibling MI_<key>_* materials -> (package path, name) of
    MI_<key>_Bag_Inst if that file exists under the Content folder."""
    for s in slots:
        res = pkg.resolve(s["ref"]) if s["ref"] else None
        mm = re.match(r"MI_([A-Za-z]+\d+)[A-Za-z]*_", (res or {}).get("name") or "")
        if mm:
            for suffix in ("Bag_Inst", "Bag_Parent"):
                nm = "MI_%s_%s" % (mm.group(1), suffix)
                f = ctx._find_by_name(nm)
                if f:
                    return ("/Game/" + os.path.relpath(f, ctx.roots[0] if ctx.roots else "").replace(os.sep, "/")[:-7]
                            if ctx.roots and f.startswith(ctx.roots[0]) else "/Game/" + nm), nm
    return None


def materials_for_slots(ctx, pkg, slots, opt=None):
    result = []
    bag_done = False
    for s in slots:
        res = pkg.resolve(s["ref"]) if s["ref"] else None
        name = res["name"] if res else s["slot"]
        if (res and name.lower().endswith("void") and not bag_done and getattr(opt, "void_bag", True)):
            bag = _bag_material_ref(ctx, pkg, slots)
            if bag:
                # CH_NPC_Void is a blank-out material the game swaps at runtime; the first void slot is the
                # bag/strap geometry, which uses the character's bag material
                bag_done = True
                res = {"package": bag[0], "name": bag[1]}
                name = bag[1]
        key = (res["package"] if res else None, name)
        if key not in ctx.mat_cache:
            params = None
            if res and res["package"]:
                try:
                    params = ctx.material_params(res["package"], res["name"])
                except Exception as e:
                    print("[uasset] material %s: %s" % (name, e))
            ctx.mat_cache[key] = build_material(ctx, name, params)
        result.append(ctx.mat_cache[key])
    return result


# ==========================================================================
# Blender object creation
# ==========================================================================
def _bname(n):
    return n[:63]


def _loc_rot_scale(loc, rot, scale=None):
    """Matrix.LocRotScale only exists in newer Blender; build it by hand (works on 2.93)."""
    m = Matrix.Translation(loc) @ rot.to_matrix().to_4x4()
    if scale is not None:
        m = m @ Matrix.Diagonal((scale[0], scale[1], scale[2], 1.0))
    return m


def build_armature(name, skel, scale):
    n = len(skel["names"])
    C = Matrix.Diagonal((1.0, -1.0, 1.0, 1.0))
    glob = []
    for i in range(n):
        q, t, s = skel["quat"][i], skel["loc"][i], skel["scale"][i]
        quat = Quaternion((float(q[3]), float(q[0]), float(q[1]), float(q[2]))).normalized()
        local = _loc_rot_scale(Vector((float(t[0]), float(t[1]), float(t[2]))), quat,
                               (float(s[0]), float(s[1]), float(s[2])))
        par = skel["parents"][i]
        glob.append(glob[par] @ local if par >= 0 else local)

    mats = []
    for g in glob:
        m = C @ g @ C
        loc, rot, _ = m.decompose()
        mats.append(_loc_rot_scale(loc * scale, rot))

    children = [[] for _ in range(n)]
    for i, p in enumerate(skel["parents"]):
        if p >= 0:
            children[p].append(i)
    min_len, def_len = 0.5 * scale, 5.0 * scale
    lengths = [0.0] * n
    for i in range(n):
        d = [(mats[c].translation - mats[i].translation).length for c in children[i]]
        d = [x for x in d if x > min_len]
        lengths[i] = min(d) if d else 0.0
    for i in range(n):
        if lengths[i] == 0.0:
            p = skel["parents"][i]
            lengths[i] = max(min_len, lengths[p] * 0.6) if p >= 0 and lengths[p] > 0 else def_len

    if bpy.context.object and bpy.context.object.mode != 'OBJECT':
        bpy.ops.object.mode_set(mode='OBJECT')
    arm = bpy.data.armatures.new(name)
    obj = bpy.data.objects.new(name, arm)
    bpy.context.collection.objects.link(obj)
    for o in bpy.context.view_layer.objects:
        o.select_set(False)
    obj.select_set(True)
    bpy.context.view_layer.objects.active = obj
    bpy.ops.object.mode_set(mode='EDIT')
    ebs = []
    for i in range(n):
        eb = arm.edit_bones.new(_bname(skel["names"][i]))
        eb.head = (0, 0, 0)
        eb.tail = (0, 0.1 * scale * 100, 0)
        eb.matrix = mats[i]
        eb.length = lengths[i]
        ebs.append(eb)
    for i, p in enumerate(skel["parents"]):
        if p >= 0:
            ebs[i].parent = ebs[p]
    bpy.ops.object.mode_set(mode='OBJECT')
    return obj


def apply_weights(obj, bone_names, bones, weights):
    N, k = bones.shape
    w = weights.astype(np.int32)
    for bi, bname in enumerate(bone_names):
        sel = (bones == bi) & (w > 0)
        rows = np.nonzero(sel.any(axis=1))[0]
        if not len(rows):
            continue
        total = np.minimum(np.where(sel, w, 0).sum(axis=1)[rows], 255)
        vg = obj.vertex_groups.new(name=_bname(bname))
        for wv in np.unique(total):
            vg.add(rows[total == wv].tolist(), float(wv) / 255.0, 'REPLACE')


def build_object(name, md, scale, use_normals, bl_materials):
    # UE: left-handed, Z-up, cm  ->  Blender: right-handed, Z-up, m (mirror Y)
    verts = md["pos"] * np.array([1, -1, 1], dtype=np.float32) * scale
    faces = md["faces"]          # mirroring Y already flips handedness: keep UE winding (verified vs normals)
    tri_mat = md["tri_mat"]
    keep = (faces[:, 0] != faces[:, 1]) & (faces[:, 1] != faces[:, 2]) & (faces[:, 0] != faces[:, 2])
    faces, tri_mat = faces[keep], tri_mat[keep]

    mesh = bpy.data.meshes.new(name)
    mesh.from_pydata(verts.tolist(), [], faces.tolist())
    mesh.update()

    if bl_materials:
        for m in bl_materials:
            mesh.materials.append(m)
        mi = np.clip(tri_mat, 0, len(bl_materials) - 1).astype(np.int32)
        mesh.polygons.foreach_set("material_index", mi)

    if md["uvs"] is not None:
        layer = mesh.uv_layers.new(name="UVMap")
        loop_v = np.empty(len(mesh.loops), dtype=np.int64)
        mesh.loops.foreach_get("vertex_index", loop_v)
        luv = md["uvs"][loop_v].copy()
        luv[:, 1] = 1.0 - luv[:, 1]
        layer.data.foreach_set("uv", luv.ravel())

    if use_normals and md["normals"] is not None:
        try:
            n = md["normals"] * np.array([1, -1, 1], dtype=np.float32)
            ln = np.linalg.norm(n, axis=1, keepdims=True)
            ln[ln == 0] = 1
            n = n / ln
            if hasattr(mesh, "use_auto_smooth"):
                mesh.use_auto_smooth = True
            mesh.polygons.foreach_set("use_smooth", [True] * len(mesh.polygons))
            mesh.normals_split_custom_set_from_vertices(n.tolist())
        except Exception as e:
            print("[uasset] custom normals failed:", e)

    obj = bpy.data.objects.new(name, mesh)
    bpy.context.collection.objects.link(obj)
    return obj


# ==========================================================================
# Levels (.umap): actors, components, lights, brushes
# ==========================================================================
_LIGHT_CLASSES = {"DirectionalLightComponent": "SUN", "PointLightComponent": "POINT",
                  "SpotLightComponent": "SPOT", "RectLightComponent": "AREA"}
# Defaults of UE 4.23 components when the property is not serialized
_LIGHT_DEFAULT_INTENSITY = {"SUN": 10.0, "POINT": 5000.0, "SPOT": 5000.0, "AREA": 5000.0}
# UE light units -> Blender. UE exposure is automatic, so these are visual approximations only.
SUN_STRENGTH_PER_UE = 0.3
WATTS_PER_UE_INTENSITY = 0.02
_MIRROR_Y = np.diag([1.0, -1.0, 1.0, 1.0])


def ue_rotator_matrix(pitch, yaw, roll):
    """UE FRotator (degrees) -> 3x3 rotation matrix in UE space (FRotator::Quaternion)."""
    hp, hy, hr = (math.radians(a) * 0.5 for a in (pitch, yaw, roll))
    sp, cp, sy, cy, sr, cr = (math.sin(hp), math.cos(hp), math.sin(hy), math.cos(hy),
                              math.sin(hr), math.cos(hr))
    x = cr * sp * sy - sr * cp * cy
    y = -cr * sp * cy - sr * cp * sy
    z = cr * cp * sy - sr * sp * cy
    w = cr * cp * cy + sr * sp * sy
    return np.array([
        [1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
        [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
        [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)]])


def ue_local_matrix(props):
    loc = props.get("RelativeLocation") or (0.0, 0.0, 0.0)
    rot = props.get("RelativeRotation") or (0.0, 0.0, 0.0)
    scl = props.get("RelativeScale3D") or (1.0, 1.0, 1.0)
    M = np.eye(4)
    M[:3, :3] = ue_rotator_matrix(*rot) * np.array(scl, dtype=float)[None, :]
    M[:3, 3] = loc
    return M


def ue_to_blender_matrix(M, scale):
    """4x4 UE matrix (cm, left-handed) -> 4x4 Blender matrix (scaled, right-handed): mirror Y."""
    B = _MIRROR_Y @ M @ _MIRROR_Y
    B[:3, 3] *= scale
    return B


def model_bounds(blob, start=8):
    """Bounds (FBoxSphereBounds: origin, half-extent, radius) of a cooked BSP Model; (origin, extent) or None."""
    for o in range(start, min(len(blob) - 28, start + 64)):
        f = struct.unpack_from("<7f", blob, o)
        if not all(math.isfinite(x) and abs(x) < 1e8 for x in f):
            continue
        ext = math.sqrt(f[3] ** 2 + f[4] ** 2 + f[5] ** 2)
        if ext > 1e-3 and min(f[3:6]) >= 0 and abs(f[6] - ext) <= 1e-3 * max(ext, 1.0):
            return np.array(f[:3]), np.array(f[3:6])
    return None


def read_instance_matrices(blob, start):
    """PerInstanceSMData of an (Hierarchical/Foliage) InstancedStaticMeshComponent: TBulkSerializeArray header
    (int32 element size, int32 count) then FMatrix rows (row-vector convention, translation in row 3).
    Returns an (N, 4, 4) array of COLUMN-convention local matrices, or None."""
    for p in range(start, len(blob) - 8):
        es, n = struct.unpack_from("<ii", blob, p)
        if es not in (64, 80) or not (0 < n < 2000000) or p + 8 + n * es > len(blob):
            continue
        a = np.frombuffer(blob, dtype=np.uint8, count=n * es, offset=p + 8).reshape(n, es)[:, :64].copy() \
            .view("<f4").reshape(n, 4, 4)
        if np.isfinite(a).all() and np.allclose(a[:, 3, 3], 1.0, atol=1e-3) and np.allclose(a[:, :3, 3], 0, atol=1e-3):
            return np.ascontiguousarray(a.transpose(0, 2, 1))
    return None


def level_streaming_names(pkg):
    """Package names of the sublevels this level streams in (LevelStreaming* exports)."""
    out = []
    for e in pkg.exports:
        if pkg.class_name(e).startswith("LevelStreaming"):
            blob = pkg.export_blob(e)
            try:
                pr = read_tagged(pkg, Reader(blob), len(blob))
            except Exception:
                continue
            v = pr.get("WorldAsset") or pr.get("PackageNameToLoad")
            if v:
                out.append(str(v).split(".")[0].split("/")[-1])
    return sorted(set(out))


def parse_level(pkg):
    """Pure parser: returns a list of placement dicts, one per scene component of every actor.
    keys: name, actor, actor_class, cls, kind, matrix (UE 4x4), props, actor_props, mesh (resolve dict), bounds"""
    cache = {}
    ends = {}

    def P(i):
        if i not in cache:
            blob = pkg.export_blob(pkg.exports[i])
            try:
                rd = Reader(blob)
                cache[i] = read_tagged(pkg, rd, len(blob))
                ends[i] = rd.p
            except Exception:
                cache[i] = {}
        return cache[i]

    n = len(pkg.exports)
    cls = [pkg.class_name(e) for e in pkg.exports]
    comp_ids = [i for i in range(n) if cls[i].endswith("Component") and cls[i] not in ("BlueprintGeneratedClass",)]
    actor_of = {}
    for i in comp_ids:
        o = pkg.exports[i]["outer"]
        if 0 < o <= n and cls[o - 1] not in ("Level", "World"):
            actor_of[i] = o - 1
    root_of = {}
    for a in set(actor_of.values()):
        rc = P(a).get("RootComponent")
        if isinstance(rc, int) and 0 < rc <= n:
            root_of[a] = rc - 1

    memo = {}

    def world(i, depth=0):
        if i in memo:
            return memo[i]
        L = ue_local_matrix(P(i))
        parent = None
        ap = P(i).get("AttachParent")
        if isinstance(ap, int) and 0 < ap <= n and ap - 1 != i:
            parent = ap - 1
        elif i in actor_of and root_of.get(actor_of[i]) not in (None, i):
            parent = root_of[actor_of[i]]       # un-parented component hangs off the actor's root
        W = L if parent is None or depth > 32 else world(parent, depth + 1) @ L
        memo[i] = W
        return W

    out = []
    for i in comp_ids:
        c = cls[i]
        pr = P(i)
        act = actor_of.get(i)
        ap = P(act) if act is not None else {}
        item = {"name": pkg.exports[act]["name"] if act is not None else pkg.exports[i]["name"],
                "comp": pkg.exports[i]["name"], "actor": act, "actor_class": cls[act] if act is not None else None,
                "cls": c, "matrix": world(i), "props": pr, "actor_props": ap, "mesh": None, "bounds": None,
                "kind": None, "instanced": False, "instances": None}
        if c in ("StaticMeshComponent", "InstancedStaticMeshComponent", "HierarchicalInstancedStaticMeshComponent",
                 "SplineMeshComponent", "FoliageInstancedStaticMeshComponent"):
            item["kind"] = "static_mesh"
            item["instanced"] = c != "StaticMeshComponent" and c != "SplineMeshComponent"
            ref = pr.get("StaticMesh")
            item["mesh"] = pkg.resolve(ref) if isinstance(ref, int) else None
            if item["instanced"]:
                item["instances"] = read_instance_matrices(pkg.export_blob(pkg.exports[i]), ends.get(i, 0))
        elif c == "SkeletalMeshComponent":
            item["kind"] = "skeletal_mesh"
            ref = pr.get("SkeletalMesh")
            item["mesh"] = pkg.resolve(ref) if isinstance(ref, int) else None
        elif c in _LIGHT_CLASSES:
            item["kind"] = "light"
        elif c == "SkyLightComponent":
            item["kind"] = "sky"
        elif c in ("ExponentialHeightFogComponent", "AtmosphericFogComponent"):
            item["kind"] = "fog"
        elif c == "BrushComponent":
            item["kind"] = "brush"
            ref = pr.get("Brush")
            if not isinstance(ref, int):
                ref = ap.get("Brush")
            if isinstance(ref, int) and 0 < ref <= n and cls[ref - 1] == "Model":
                item["bounds"] = model_bounds(pkg.export_blob(pkg.exports[ref - 1]))
        elif c in ("DecalComponent", "AudioComponent") or "ReflectionCapture" in c:
            item["kind"] = "empty"
        else:
            continue
        out.append(item)
    return out


def _srgb_to_linear(c):
    c = c / 255.0
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def _color_linear(col):
    if not col:
        return (1.0, 1.0, 1.0)
    return tuple(_srgb_to_linear(float(x)) for x in col[:3])


def _store_props(obj, d, prefix=""):
    for k, v in d.items():
        try:
            if isinstance(v, (bool, int, float, str)):
                obj[prefix + k] = v
            elif isinstance(v, (tuple, list)) and v and all(isinstance(x, (int, float)) for x in v):
                obj[prefix + k] = [float(x) for x in v]
            elif isinstance(v, dict):
                obj[prefix + k] = json.dumps(v, default=str)[:30000]
        except Exception:
            pass


def _move_to_collection(obj, coll):
    for c in list(obj.users_collection):
        c.objects.unlink(obj)
    coll.objects.link(obj)
    for ch in obj.children:
        _move_to_collection(ch, coll)


def _lamp_matrix(B):
    """Blender lights shine along local -Z, Unreal lights along local +X; drop scale."""
    loc, rot, _ = Matrix(B.tolist()).decompose()
    fix = Matrix.Rotation(math.radians(-90.0), 4, 'Y')
    return Matrix.Translation(loc) @ rot.to_matrix().to_4x4() @ fix


def build_level(ctx, pkg, opt, report, import_mesh):
    """Create Blender objects for a parsed level. import_mesh(ctx, pkg, exp, cls) -> list of new objects."""
    items = parse_level(pkg)
    if not items:
        report({'WARNING'}, "No placeable components found in this level")
        return 0
    name = os.path.splitext(os.path.basename(pkg.path))[0]
    root = bpy.data.collections.new(name)
    bpy.context.scene.collection.children.link(root)
    subs = {}

    def coll(kind):
        if kind not in subs:
            c = bpy.data.collections.new("%s_%s" % (name, kind))
            root.children.link(c)
            subs[kind] = c
        return subs[kind]

    meshes = {}
    created = 0
    missing = set()
    skipped_instanced = 0
    total_instances = 0
    cut = 0
    for it in items:
        B = ue_to_blender_matrix(it["matrix"], opt.scale)
        pr, kind = it["props"], it["kind"]
        label = it["name"] if it["actor"] is not None else it["comp"]
        obj = None
        if kind in ("static_mesh", "skeletal_mesh"):
            if not opt.import_level_meshes:
                continue
            if it.get("instanced") and it.get("instances") is None:
                skipped_instanced += 1
            ref = it["mesh"]
            f = ctx.find_package_file(ref["package"]) if ref and ref.get("package") else None
            if f is None:
                if ref:
                    missing.add(ref.get("package") or ref["name"])
                obj = bpy.data.objects.new(label, None)
                obj.empty_display_type = 'PLAIN_AXES'
                obj["missing_mesh"] = (ref or {}).get("package") or (ref or {}).get("name") or ""
                coll("Meshes").objects.link(obj)
            else:
                key = f
                if key in meshes and kind == "static_mesh" and meshes[key].type == 'MESH':
                    obj = bpy.data.objects.new(label, meshes[key].data)     # shared mesh data
                    coll("Meshes").objects.link(obj)
                else:
                    mp = ctx.load_package(f)
                    exp = None
                    if mp is not None:
                        want = "StaticMesh" if kind == "static_mesh" else "SkeletalMesh"
                        exp = next((e for e in mp.exports if mp.class_name(e) == want), None)
                    new = import_mesh(ctx, mp, exp, want) if exp is not None else []
                    top = [o for o in new if o.parent is None]
                    if not top:
                        missing.add(ref["package"])
                        continue
                    obj = top[0]
                    obj.name = label
                    for o in new:
                        _move_to_collection(o, coll("Meshes")) if o.parent is None else None
                    if kind == "static_mesh":
                        meshes[key] = obj
            obj.matrix_world = Matrix(B.tolist())
            if it.get("instanced") and it.get("instances") is not None:
                inst = it.get("instances")
                total_instances += len(inst)
                shown = inst[:max(0, int(opt.max_instances))]
                cut += len(inst) - len(shown)
                if obj.type == 'MESH':
                    for k, Mi in enumerate(shown):
                        o2 = bpy.data.objects.new("%s.%d" % (label, k + 1), obj.data)
                        coll("Instances").objects.link(o2)
                        o2.matrix_world = Matrix(ue_to_blender_matrix(it["matrix"] @ Mi, opt.scale).tolist())
                    obj.hide_set(True)              # the original only carries the component transform
                else:
                    # mesh asset missing: keep the placement as a vertex cloud (one vertex per instance)
                    pts = np.array([(it["matrix"] @ Mi)[:3, 3] for Mi in shown]) * np.array([1, -1, 1]) * opt.scale
                    me = bpy.data.meshes.new(label + "_points")
                    me.from_pydata(pts.tolist(), [], [])
                    po = bpy.data.objects.new(label + "_instances", me)
                    po["missing_mesh"] = obj.get("missing_mesh", "")
                    po["instance_count"] = len(inst)
                    coll("Instances").objects.link(po)
        elif kind == "light":
            lt = _LIGHT_CLASSES[it["cls"]]
            data = bpy.data.lights.new(label, lt)
            inten = float(pr.get("Intensity", _LIGHT_DEFAULT_INTENSITY[lt]))
            data.color = _color_linear(pr.get("LightColor", (255, 255, 255)))
            data.use_shadow = bool(pr.get("CastShadows", True))
            if lt == "SUN":
                data.energy = inten * SUN_STRENGTH_PER_UE * opt.light_scale
                data.angle = math.radians(float(pr.get("LightSourceAngle", 0.5357)))
            else:
                data.energy = inten * WATTS_PER_UE_INTENSITY * opt.light_scale
                data.shadow_soft_size = float(pr.get("SourceRadius", 0.0)) * opt.scale
                if lt == "SPOT":
                    outer = float(pr.get("OuterConeAngle", 44.0))
                    inner = float(pr.get("InnerConeAngle", 0.0))
                    data.spot_size = min(math.radians(2 * outer), math.pi)
                    data.spot_blend = max(0.0, min(1.0, 1.0 - inner / outer)) if outer > 0 else 0.0
            obj = bpy.data.objects.new(label, data)
            coll("Lights").objects.link(obj)
            obj.matrix_world = _lamp_matrix(B)
            _store_props(obj, {k: pr[k] for k in ("Intensity", "AttenuationRadius", "SourceRadius", "Temperature",
                                                  "bUseTemperature", "LightColor") if k in pr}, "ue_")
        elif kind == "sky":
            if opt.set_world:
                w = bpy.context.scene.world or bpy.data.worlds.new("World")
                bpy.context.scene.world = w
                try:
                    w.use_nodes = True
                except Exception:
                    pass
                bg = w.node_tree.nodes.get("Background") if w.node_tree else None
                if bg:
                    bg.inputs["Color"].default_value = _color_linear(pr.get("LightColor", (255, 255, 255))) + (1.0,)
                    bg.inputs["Strength"].default_value = 1.0 * opt.light_scale
            obj = bpy.data.objects.new(label, None)
            obj.empty_display_type = 'SPHERE'
            obj.empty_display_size = 1.0
            coll("Atmosphere").objects.link(obj)
            obj.matrix_world = Matrix(B.tolist())
            _store_props(obj, {k: pr[k] for k in ("Intensity", "LightColor") if k in pr}, "ue_")
        elif kind in ("fog", "empty"):
            obj = bpy.data.objects.new(label, None)
            obj.empty_display_type = 'ARROWS' if kind == "fog" else 'PLAIN_AXES'
            if "ReflectionCapture" in it["cls"] and pr.get("InfluenceRadius"):
                obj.empty_display_type = 'SPHERE'
                obj.empty_display_size = float(pr["InfluenceRadius"]) * opt.scale
            coll("Atmosphere" if kind == "fog" else "Other").objects.link(obj)
            obj.matrix_world = Matrix(B.tolist())
            _store_props(obj, pr, "ue_")
        elif kind == "brush":
            bnd = it["bounds"]
            if bnd is None:
                continue
            org, ext = bnd
            sg = np.array([[-1, -1, -1], [1, -1, -1], [1, 1, -1], [-1, 1, -1],
                           [-1, -1, 1], [1, -1, 1], [1, 1, 1], [-1, 1, 1]], dtype=float)
            v = (org[None, :] + sg * ext[None, :]) * np.array([1, -1, 1]) * opt.scale
            mesh = bpy.data.meshes.new(label)
            mesh.from_pydata(v.tolist(), [], [[0, 1, 2, 3], [4, 7, 6, 5], [0, 4, 5, 1], [1, 5, 6, 2], [2, 6, 7, 3], [3, 7, 4, 0]])
            mesh.update()
            obj = bpy.data.objects.new(label, mesh)
            obj.display_type = 'WIRE'
            coll("Volumes").objects.link(obj)
            obj.matrix_world = Matrix(B.tolist())
            obj["ue_class"] = it["actor_class"] or ""
            _store_props(obj, {k: v2 for k, v2 in it["actor_props"].items()
                               if k in ("bUnbound", "BlendRadius", "BlendWeight", "Priority", "Settings", "bEnabled",
                                        "BrushType")}, "ue_")
        if obj is not None:
            obj["ue_actor_class"] = it["actor_class"] or ""
            created += 1
    if "Volumes" in subs:
        subs["Volumes"].hide_viewport = True        # volumes can be kilometres wide; unhide when needed
    if missing:
        report({'INFO'}, "%d mesh asset(s) not found under the Content folder (axes placed instead): %s"
               % (len(missing), ", ".join(sorted(missing)[:5])))
    if skipped_instanced:
        report({'WARNING'}, "%d instanced mesh component(s): per-instance data could not be read, "
                            "only the component origin was placed" % skipped_instanced)
    if total_instances:
        report({'INFO'}, "%d mesh instance(s) read%s" % (total_instances, (
            " (%d beyond 'Max Instances' skipped)" % cut) if cut else ""))
    streamed = level_streaming_names(pkg)
    if streamed:
        report({'INFO'}, "Streams %d sublevel(s) (import them separately): %s" % (
            len(streamed), ", ".join(streamed[:8])))
    return created


def import_mesh_export(ctx, pkg, exp, cls, opt, report):
    """Import one StaticMesh / SkeletalMesh export. Returns the list of created objects ([] on failure);
    the first object without a parent is the one to place."""
    skeletal = cls == "SkeletalMesh"
    try:
        md = extract_mesh(pkg, exp, skeletal)
    except Exception as e:
        import traceback
        traceback.print_exc()
        report({'WARNING'}, "%s: parse error: %s" % (exp["name"], e))
        return []
    if md is None:
        report({'WARNING'}, "%s (%s): no inline geometry found (maybe streamed in .ubulk)" % (exp["name"], cls))
        return []

    bl_mats = []
    if opt.import_materials and md["slots"]:
        bl_mats = materials_for_slots(ctx, pkg, md["slots"], opt)
    elif opt.import_materials:
        report({'INFO'}, "%s: material slots not located" % exp["name"])

    obj = build_object(exp["name"], md, opt.scale, opt.use_normals, bl_mats)
    created = [obj]

    if skeletal and opt.import_skeleton:
        skel = md["skeleton"]
        if skel is None:
            report({'WARNING'}, "%s: reference skeleton not found" % exp["name"])
        else:
            rig = skel
            if opt.use_skeleton_asset:
                asset = ctx.load_skeleton_asset(md["skeleton_ref"])
                if asset is None:
                    report({'INFO'}, "%s: Skeleton asset not found, using the mesh's own bones" % exp["name"])
                else:
                    rig = merge_skeletons(skel, asset)
                    if rig["extra"]:
                        report({'INFO'}, "%s: %d mesh bone(s) not in the Skeleton asset were added: %s"
                               % (exp["name"], len(rig["extra"]), ", ".join(rig["extra"][:6])))
            arm = build_armature(exp["name"] + "_Armature", rig, opt.scale)
            created.append(arm)
            if md["bones"] is not None:
                # bone indices refer to the MESH skeleton; vertex groups are named by bone
                m2r = rig.get("mesh_to_rig")
                wn = [rig["names"][j] for j in m2r] if m2r else skel["names"]
                apply_weights(obj, wn, md["bones"], md["weights"])
            else:
                report({'WARNING'}, "%s: skin weights not found (armature only)" % exp["name"])
            obj.parent = arm
            mod = obj.modifiers.new("Armature", 'ARMATURE')
            mod.object = arm
    return created


# ==========================================================================
# Operator
# ==========================================================================
class UASSET_AddonPreferences(bpy.types.AddonPreferences):
    """Folders are remembered here: a folder picker cannot be opened from inside the import dialog
    (Blender allows one file browser at a time), so the dialog fields are plain text and fall back to these."""
    bl_idname = __name__

    content_root: StringProperty(name="Content Folder", subtype='DIR_PATH',
                                 description="Folder that /Game/ maps to (the 'Content' folder of the extracted game)")
    texture_dir: StringProperty(name="Texture Folder", subtype='DIR_PATH',
                                description="Folder with textures exported to PNG/TGA/DDS")
    export_dir: StringProperty(name="Texture Export Folder", subtype='DIR_PATH',
                               description="Default destination for converted textures")

    def draw(self, context):
        col = self.layout.column()
        col.prop(self, "content_root")
        col.prop(self, "texture_dir")
        col.prop(self, "export_dir")
        col.label(text="Used when the matching field in the import dialog is left empty.")


def _pref(context, name):
    try:
        return getattr(context.preferences.addons[__name__].preferences, name, "") or ""
    except Exception:
        return ""


class IMPORT_OT_uasset(bpy.types.Operator, ImportHelper):
    bl_idname = "import_scene.uasset_ue423"
    bl_label = "Import Unreal Asset (UE 4.23)"
    bl_options = {'REGISTER', 'UNDO'}

    filename_ext = ".uasset"
    filter_glob: StringProperty(default="*.uasset;*.umap", options={'HIDDEN'})

    scale: FloatProperty(name="Scale", default=0.01, min=0.0001, max=100.0,
                         description="UE units are cm; 0.01 gives metres")
    use_normals: BoolProperty(name="Import Normals", default=True)
    import_skeleton: BoolProperty(name="Import Skeleton + Weights", default=True)
    import_materials: BoolProperty(name="Import Materials", default=True)
    use_skeleton_asset: BoolProperty(
        name="Use Full Skeleton Asset", default=True,
        description="Build the armature from the shared Skeleton asset (all bones, e.g. unused facial bones) "
                    "instead of only the bones stored in the mesh. Needs the Skeleton .uasset under the Content folder")
    flip_normal_green: BoolProperty(
        name="Flip Normal Green (DirectX)", default=True,
        description="Unreal normal maps are DirectX-style; Blender expects OpenGL. Turn off if lighting "
                    "on the normal-mapped materials looks inverted")
    content_root: StringProperty(
        name="Content Folder", default="",
        description="Folder that /Game/ maps to (the 'Content' folder of the extracted game). "
                    "Leave empty to auto-detect from the .uasset location")
    texture_dir: StringProperty(
        name="Texture Folder", default="",
        description="Folder with textures exported to PNG/TGA/DDS (e.g. FModel export). "
                    "Searched recursively by texture name")
    import_level_meshes: BoolProperty(
        name="Level: Import Meshes", default=True,
        description="When importing a .umap, also import the StaticMesh/SkeletalMesh assets its actors use "
                    "(found under the Content folder) and place them. Off = lights and volumes only")
    set_world: BoolProperty(
        name="Level: Sky Light to World", default=True,
        description="When importing a .umap, set the world background colour from the Sky Light")
    light_scale: FloatProperty(
        name="Level: Light Strength", default=1.0, min=0.0, max=1000.0,
        description="Multiplier on the converted light energy. Unreal exposure is automatic, so light "
                    "units only map approximately; adjust to taste")
    max_instances: IntProperty(
        name="Level: Max Instances", default=5000, min=0, max=1000000,
        description="Per instanced/foliage component, create at most this many mesh instances (each is a lightweight "
                    "object sharing the mesh data)")
    void_bag: BoolProperty(
        name="Bag On Void Slot", default=True,
        description="Meshes such as CH_S_MaxDarkRoom01 mark the bag with the blank-out material CH_NPC_Void. "
                    "Use the character's own bag material (MI_<name>_Bag_Inst) there when it is available; "
                    "otherwise the slot stays transparent")
    export_textures: BoolProperty(
        name="Export Textures", default=False,
        description="Also write every texture decoded from a .uasset to image files (choose the format below). "
                    "Importing a Texture2D .uasset on its own just converts it")
    texture_format: EnumProperty(name="Format", items=TEXTURE_FORMATS, default="PNG")
    export_dir: StringProperty(
        name="Export Folder", default="",
        description="Where converted textures go. Empty = a 'Textures_Exported' folder next to the imported file")
    files: CollectionProperty(type=bpy.types.OperatorFileListElement, options={'HIDDEN', 'SKIP_SAVE'})
    directory: StringProperty(subtype='DIR_PATH', options={'HIDDEN', 'SKIP_SAVE'})
    dump_info: BoolProperty(name="Print package info to console", default=True)

    def execute(self, context):
        paths = [os.path.join(self.directory, f.name) for f in self.files] if self.files and self.directory \
            else [self.filepath]
        done = False
        for pth in paths:
            if self._import_one(context, pth) == {'FINISHED'}:
                done = True
        return {'FINISHED'} if done else {'CANCELLED'}

    def _import_one(self, context, filepath):
        try:
            pkg = Package(filepath)
        except Exception as e:
            self.report({'ERROR'}, "Failed to parse package: %s" % e)
            return {'CANCELLED'}

        if self.dump_info:
            print("[uasset] %s  UE4 ver=%d  names=%d exports=%d imports=%d" % (
                filepath, pkg.ue4_ver, len(pkg.names), len(pkg.exports), len(pkg.imports)))
            for e in pkg.exports:
                print("   export: %-40s class=%-24s size=%d" % (e["name"], pkg.class_name(e), e["size"]))

        ctx = Ctx(filepath, bpy.path.abspath(self.content_root or _pref(context, "content_root")),
                  bpy.path.abspath(self.texture_dir or _pref(context, "texture_dir")))
        ctx.flip_green = self.flip_normal_green
        if self.export_textures:
            ctx.export_dir = bpy.path.abspath(self.export_dir or _pref(context, "export_dir")) or os.path.join(os.path.dirname(os.path.abspath(filepath)),
                                                             "Textures_Exported")
            ctx.export_format = self.texture_format

        classes = {pkg.class_name(e) for e in pkg.exports}
        if "MapBuildDataRegistry" in classes:
            self.report({'WARNING'}, "This is a map's BuiltData package: it only holds baked lighting "
                                     "(lightmaps, shadow maps, probes), which has no Blender equivalent. "
                                     "Import the .umap instead.")
            return {'CANCELLED'}
        if "Level" in classes and "World" in classes:
            n = build_level(ctx, pkg, self, self.report,
                            lambda c, p, e, k: import_mesh_export(c, p, e, k, self, self.report))
            if n == 0:
                return {'CANCELLED'}
            self._report_ctx(ctx)
            self.report({'INFO'}, "Imported level: %d object(s)" % n)
            return {'FINISHED'}

        if "Texture2D" in classes and not classes & {"StaticMesh", "SkeletalMesh"}:
            return self._convert_texture(context, pkg, filepath)

        count = 0
        for exp in pkg.exports:
            cls = pkg.class_name(exp)
            if cls not in ("StaticMesh", "SkeletalMesh"):
                continue
            if import_mesh_export(ctx, pkg, exp, cls, self, self.report):
                count += 1

        self._report_ctx(ctx)
        if count == 0:
            self.report({'WARNING'}, "No meshes imported. See console for package contents.")
            return {'CANCELLED'}
        self.report({'INFO'}, "Imported %d mesh(es)" % count)
        return {'FINISHED'}

    def _convert_texture(self, context, pkg, filepath):
        """A lone Texture2D .uasset: decode it, write it in the chosen format and load it into Blender."""
        name = os.path.splitext(os.path.basename(filepath))[0]
        out = bpy.path.abspath(self.export_dir or _pref(context, "export_dir")) or os.path.join(
            os.path.dirname(os.path.abspath(filepath)), "Textures_Exported")
        try:
            res = decode_texture_package(pkg, filepath, with_raw=True)
            if res is None:
                raise ValueError("unsupported pixel format or no readable mip")
            path = export_texture_file(out, name, res, self.texture_format)
        except Exception as e:
            self.report({'ERROR'}, "%s: %s" % (name, e))
            return {'CANCELLED'}
        try:
            bpy.data.images.load(path, check_existing=True)
        except Exception:
            pass
        self.report({'INFO'}, "Texture %s (%dx%d %s) -> %s" % (name, res[0], res[1], res[3][3:], path))
        return {'FINISHED'}

    def _report_ctx(self, ctx):
        if ctx.substituted:
            self.report({'INFO'}, "Material file(s) not found, base-character material used instead: %s"
                        % ", ".join(sorted(ctx.substituted)))
        if ctx.missing_parents:
            self.report({'INFO'}, "Parent material(s) not found, switch defaults assumed: %s"
                        % ", ".join(sorted(ctx.missing_parents)))
        if ctx.exported:
            self.report({'INFO'}, "Exported %d texture(s) as %s to %s" % (
                len(ctx.exported), ctx.export_format, ctx.export_dir))
        if ctx.missing_textures:
            self.report({'INFO'}, "%d texture(s) not found on disk (placeholders created): %s" % (
                len(ctx.missing_textures), ", ".join(sorted(ctx.missing_textures)[:6])))


def menu_func(self, context):
    self.layout.operator(IMPORT_OT_uasset.bl_idname, text="Unreal Asset / Map (.uasset, .umap, UE 4.23)")


def register():
    bpy.utils.register_class(UASSET_AddonPreferences)
    bpy.utils.register_class(IMPORT_OT_uasset)
    bpy.types.TOPBAR_MT_file_import.append(menu_func)


def unregister():
    bpy.types.TOPBAR_MT_file_import.remove(menu_func)
    bpy.utils.unregister_class(IMPORT_OT_uasset)
    bpy.utils.unregister_class(UASSET_AddonPreferences)


if __name__ == "__main__":
    register()

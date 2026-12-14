bl_info = {
    "name": "UE 4.23 .uasset Importer (Life is Strange Remastered)",
    "author": "community",
    "version": (0, 6, 0),
    "blender": (2, 93, 0),
    "location": "File > Import > Unreal Asset / Map (.uasset, .umap, UE 4.23) and Unreal Texture / Material (.uasset); File > Export > UE 4.23 Asset patch",
    "description": "Imports StaticMesh / SkeletalMesh (optionally split by material or section), PhysicsAsset "
                   "and .umap levels from cooked UE4.23 packages with armature, skin weights, materials, lights and volumes",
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


def uv_layout(blob, p, N):
    """Byte layout of the FStaticMeshVertexBuffer at p: dict(tan, tan_stride, hi_tan, uv, uv_stride, full_uv, ntex) or None."""
    try:
        p += 2
        ntex, nv, full_uv, hi_tan = struct.unpack_from('<4i', blob, p)
        p += 16
        if nv != N or not (0 <= ntex <= 8):
            return None
        es, cnt = struct.unpack_from('<2i', blob, p)
        tan = p + 8
        p += 8 + es * cnt
        es2, cnt2 = struct.unpack_from('<2i', blob, p)
        return {'tan': tan, 'tan_stride': es, 'hi_tan': hi_tan, 'uv': p + 8, 'uv_stride': es2, 'full_uv': full_uv,
                'ntex': ntex}
    except struct.error:
        return None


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
def find_skin_weights(blob, N, lo, want_off=False):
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
                if want_off:
                    return arr[:, :k].copy(), w.copy(), ds, stride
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
           "sections": sections, "bones": None, "weights": None,
           "offs": {"pos": start, "N": N, "uv": uv_layout(blob, end_pos, N), "skin": None}}

    if skeletal and skel:
        sw = find_skin_weights(blob, N, end_pos, True)
        if sw is not None:
            local, weights, sw_off, sw_stride = sw
            out["offs"]["skin"] = (sw_off, sw_stride)
            out["local_bones"] = local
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

def _expand565(c):
    """RGB565 uint16 -> (n, 3) int16, bit replication (identical to round(v * 255 / max))."""
    r = (c >> 11) & 31
    g = (c >> 5) & 63
    b = c & 31
    return np.stack([(r << 3) | (r >> 2), (g << 2) | (g >> 4), (b << 3) | (b >> 2)], axis=-1).astype(np.int16)


_SHIFTS16 = (2 * np.arange(16, dtype=np.uint32))
_BC_CHUNK = 1 << 16                    # blocks per chunk: keeps temporaries in cache and memory small


def _bc1(blocks, force_opaque4=False):
    """blocks: (n,8) uint8 -> (n,16,4) uint8 RGBA (integer maths, processed in chunks)"""
    n = len(blocks)
    out = np.empty((n, 16, 4), np.uint8)
    for a in range(0, n, _BC_CHUNK):
        out[a:a + _BC_CHUNK] = _bc1_chunk(blocks[a:a + _BC_CHUNK], force_opaque4)
    return out


def _bc1_chunk(blocks, force_opaque4):
    n = len(blocks)
    c0 = blocks[:, 0].astype(np.uint16) | (blocks[:, 1].astype(np.uint16) << 8)
    c1 = blocks[:, 2].astype(np.uint16) | (blocks[:, 3].astype(np.uint16) << 8)
    p0, p1 = _expand565(c0), _expand565(c1)
    pal = np.empty((n, 4, 4), np.uint8)
    pal[:, :, 3] = 255
    pal[:, 0, :3], pal[:, 1, :3] = p0, p1
    four = ((c0 > c1) | bool(force_opaque4))[:, None]
    s = p0 + p1
    half = (s >> 1) + ((s & 1) & ((s >> 1) & 1))          # (p0 + p1) / 2, ties to even like np.rint
    pal[:, 2, :3] = np.where(four, (2 * p0 + p1 + 1) // 3, half)
    pal[:, 3, :3] = np.where(four, (p0 + 2 * p1 + 1) // 3, 0)
    pal[:, 3, 3] = np.where(four[:, 0], 255, 0)
    bits = np.ascontiguousarray(blocks[:, 4:8]).view('<u4')[:, 0]
    idx = ((bits[:, None] >> _SHIFTS16) & 3).astype(np.intp)
    return pal[np.arange(n)[:, None], idx]


def _bc4(blocks):
    """blocks: (n,8) uint8 -> (n,16) uint8"""
    n = len(blocks)
    out = np.empty((n, 16), np.uint8)
    for a in range(0, n, _BC_CHUNK):
        out[a:a + _BC_CHUNK] = _bc4_chunk(blocks[a:a + _BC_CHUNK])
    return out


def _bc4_chunk(blocks):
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
    pal8 = np.clip(np.rint(pal), 0, 255).astype(np.uint8)
    raw = np.zeros((n, 8), np.uint8)
    raw[:, :6] = blocks[:, 2:8]
    bits = np.ascontiguousarray(raw).view('<u8')[:, 0]
    idx = ((bits[:, None] >> np.arange(0, 48, 3, dtype=np.uint64)) & 7).astype(np.intp)
    return pal8[np.arange(n)[:, None], idx]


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
        out = np.empty(r.shape + (4,), np.uint8)
        out[..., 0], out[..., 1], out[..., 3] = r, g, 255
        for a in range(0, len(r), _BC_CHUNK):
            x = r[a:a + _BC_CHUNK] / 127.5 - 1.0
            y = g[a:a + _BC_CHUNK] / 127.5 - 1.0
            z = np.sqrt(np.clip(1.0 - x * x - y * y, 0, 1))
            out[a:a + _BC_CHUNK, :, 2] = np.rint((z + 1) * 127.5)
        return _assemble(out, w, h, 4)
    if fmt == "PF_B8G8R8A8":
        a = np.frombuffer(data, np.uint8, w * h * 4).reshape(h, w, 4)
        return a[:, :, [2, 1, 0, 3]].copy()
    if fmt == "PF_G8":
        a = np.frombuffer(data, np.uint8, w * h).reshape(h, w)
        return np.stack([a, a, a, np.full_like(a, 255)], axis=-1)
    return None


def decode_cube_package(pkg, path):
    """TextureCube (e.g. TX_FX_EyeHighlights_SixPoint_ENV) -> float32 array (6, h, w, 4), face order +X -X +Y -Y +Z -Z
    (D3D), largest mip, or None. Supports PF_FloatRGBA (half) and PF_B8G8R8A8."""
    exp = next((e for e in pkg.exports if pkg.class_name(e) == "TextureCube"), None)
    if exp is None:
        return None
    blob = pkg.export_blob(exp)
    r = Reader(blob)
    read_tagged(pkg, r, len(blob))
    p = r.p
    if struct.unpack_from('<i', blob, p)[0]:
        p += 16
    p += 8
    if struct.unpack_from('<i', blob, p)[0] != 1:
        return None
    p += 4 + 16
    sx, sy, nslices = struct.unpack_from('<3i', blob, p)
    p += 12
    n = struct.unpack_from('<i', blob, p)[0]
    p += 4
    fmt = blob[p:p + n - 1].decode("latin-1")
    p += n + 8
    cooked, flags, cnt, sod = struct.unpack_from('<4i', blob, p)
    p += 24
    if not (flags & 0x40 or not (flags & 0x501)) or nslices != 6:
        return None                          # only inline mips are handled
    data = blob[p:p + sod]
    if fmt == "PF_FloatRGBA":
        a = np.frombuffer(data, np.float16, 6 * sx * sy * 4).astype(np.float32)
    elif fmt == "PF_B8G8R8A8":
        a = np.frombuffer(data, np.uint8, 6 * sx * sy * 4).reshape(6, sy, sx, 4)[..., [2, 1, 0, 3]].astype(np.float32) / 255.0
    else:
        return None
    return a.reshape(6, sy, sx, 4)


def cube_to_equirect(faces, width=512, height=256):
    """Resample a (6,h,w,4) UE cube (world: X fwd, Y right, Z up) into an equirectangular float image laid out for
    Blender's Environment Texture node (Blender world = UE with Y mirrored). Returns (height, width, 3), rows bottom-first."""
    n = faces.shape[1]
    u = (np.arange(width) + 0.5) / width
    v = (np.arange(height) + 0.5) / height
    phi = (0.5 - u) * 2 * np.pi                       # Blender: u = 0.5 - atan2(y, x) / 2pi
    theta = (v - 0.5) * np.pi                         # v = 0.5 + asin(z) / pi
    ph, th = np.meshgrid(phi, theta)
    bx, by, bz = np.cos(th) * np.cos(ph), np.cos(th) * np.sin(ph), np.sin(th)
    x, y, z = bx, -by, bz                             # UE direction
    ax, ay, az = np.abs(x), np.abs(y), np.abs(z)
    face = np.empty(x.shape, np.int32)
    U = np.empty_like(x)
    V = np.empty_like(x)
    mx = (ax >= ay) & (ax >= az)
    my = ~mx & (ay >= az)
    mz = ~mx & ~my
    for m_, f_p, f_n, up, un, vp, vn in (
            (mx, 0, 1, lambda: -z / ax, lambda: z / ax, lambda: -y / ax, lambda: -y / ax),
            (my, 2, 3, lambda: x / ay, lambda: x / ay, lambda: z / ay, lambda: -z / ay),
            (mz, 4, 5, lambda: x / az, lambda: -x / az, lambda: -y / az, lambda: -y / az)):
        pos = {0: x, 2: y, 4: z}[f_p] > 0
        face[m_] = np.where(pos, f_p, f_n)[m_]
        U[m_] = np.where(pos, up(), un())[m_]
        V[m_] = np.where(pos, vp(), vn())[m_]
    fx = np.clip((U + 1) * 0.5 * n - 0.5, 0, n - 1)
    fy = np.clip((V + 1) * 0.5 * n - 0.5, 0, n - 1)
    x0, y0 = np.floor(fx).astype(int), np.floor(fy).astype(int)
    x1, y1 = np.minimum(x0 + 1, n - 1), np.minimum(y0 + 1, n - 1)
    tx, ty = (fx - x0)[..., None], (fy - y0)[..., None]
    rgb = faces[..., :3]
    out = (rgb[face, y0, x0] * (1 - tx) * (1 - ty) + rgb[face, y0, x1] * tx * (1 - ty) +
           rgb[face, y1, x0] * (1 - tx) * ty + rgb[face, y1, x1] * tx * ty)
    return out.astype(np.float32)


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
        self.prefetched = {}
        self.mat_cache = {}
        self.missing_textures = set()
        self.missing_parents = set()
        self.missing_materials = set()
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
        if not path and depth == 0:
            # Some meshes reference MT_M_<Name> / MT_<Name> materials; the matching instance is usually MI_<Name>
            head, _, leaf = pkgpath.rpartition("/")
            m_ = re.match(r"(?i)^MT_(?:M_)?(.+)$", leaf)
            if m_:
                cands = ["MI_" + m_.group(1), "MI_" + re.sub(r"(?i)wheelchair", "Wheelchair", m_.group(1))]
                for alt in cands:
                    path = self.find_package_file(head + "/" + alt)
                    if path:
                        self.substituted.add("%s -> %s" % (leaf, alt))
                        objname = alt
                        break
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
            res = self.prefetched.pop(tname, None) or decode_texture_package(pkg, f, with_raw=True)
        except Exception as e:
            print("[uasset] texture %s: %s" % (tname, e))
            return None
        if res is None:
            return None
        if self.export_dir:
            self.export_texture(tname, res)
        w, h, rgba = res[:3]
        img = bpy.data.images.new(tname, w, h, alpha=True)
        img["ue_source"] = f
        buf = np.empty(rgba.shape, np.float32)
        np.multiply(rgba[::-1], np.float32(1.0 / 255.0), out=buf)
        img.pixels.foreach_set(buf.ravel())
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

    def get_env_equirect(self, tname, tpkg):
        """Equirectangular float image (Blender world orientation) from a TextureCube .uasset, or None."""
        name = tname + " (equirect)"
        img = bpy.data.images.get(name)
        if img is not None:
            return img
        f = self.find_package_file(tpkg) if tpkg else None
        pk = self.load_package(f) if f else None
        if not pk:
            return None
        try:
            faces = decode_cube_package(pk, f)
            if faces is None:
                return None
            eq = cube_to_equirect(faces)
        except Exception as e:
            print("[uasset] cube texture %s: %s" % (tname, e))
            return None
        h, w = eq.shape[:2]
        img = bpy.data.images.new(name, w, h, alpha=False, float_buffer=True)
        px = np.ones((h, w, 4), np.float32)
        px[..., :3] = eq
        img.pixels.foreach_set(px.ravel())
        try:
            img.pack()                      # pack first: packing after the colour-space change fails for float buffers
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
    return n.outputs["Value"] if op in ('LENGTH', 'DOT_PRODUCT', 'DISTANCE') else n.outputs["Vector"]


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
    if not alpha:
        # The game reads only RGB here; the cooked alpha is often a different mask (Victoria's hair BC is 0 over
        # most of the map). Blender would multiply colour by alpha and turn those texels black.
        try:
            img.alpha_mode = 'CHANNEL_PACKED'
        except Exception:
            pass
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


# Multiplier applied to the instance's Pupil Scale, keyed by the lower-case iris texture name (see build_eye_material).
EYE_PUPIL_DILATION = {'t_chloe01_eye': 1.15}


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
    # Game-matching dilation. The shader formula is exact for the raw instance value, but in-game screenshots of Chloe show a
    # visibly larger pupil than the formula gives with her real iris texture (baked pupil ~0.46 of the iris, smaller than
    # Max's 0.5), so instances that use T_Chloe01_Eye (Chloe, Joyce, Nathan) get Pupil Scale x EYE_PUPIL_DILATION. It is
    # a plain multiplier on the exposed "Pupil Scale" value; the raw instance value is kept in "Pupil Scale (MI value)".
    _iris_tex = tex("Iris Base Color Map")
    _iris_name = (_iris_tex[0] if isinstance(_iris_tex, (tuple, list)) else str(_iris_tex or "")).lower()
    _dil = EYE_PUPIL_DILATION.get(_iris_name, 1.0)
    _ps_raw = S("Pupil Scale", 1.0)
    pupil = _nvalue(nt, "Pupil Scale", _ps_raw * _dil, (-1500, y - 180))
    try:
        mat["Pupil Scale (MI value)"] = float(_ps_raw)
        mat["Pupil Dilation (applied)"] = float(_dil)
    except Exception:
        pass
    iris_b = _nvalue(nt, "Iris Brightness", S("Iris Brightness", 1.0), (-1500, y - 270))
    lim_f = _nvalue(nt, "Limbus Falloff", S("Limbus Falloff", 8.0), (-1500, y - 360))
    lim_s = _nvalue(nt, "Limbus Scale", S("Limbus Scale", 2.15), (-1500, y - 450))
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

    # Static switch "Enable Eye Redness" compiles a second shader permutation (e.g. MI_Kate01_Eye_E2_4C_CampusB_LD2): the
    # eye-socket shadow colour / radius / hardness are lerped towards the Eye Redness values by Eye Redness Weight (w):
    # colour = lerp(Shadow Color, Redness Color, w), radius = lerp(Shadow Radius, Redness Radius, w), hardness likewise.
    if params.get("static", {}).get("Enable Eye Redness"):
        rw = _nvalue(nt, "Eye Redness Weight", S("Eye Redness Weight", 0.0), (-1500, -830))
        rr_ = _nvalue(nt, "Eye Redness Radius", S(("Eye Redness Radius ", "Eye Redness Radius"), 0.314), (-1500, -920))
        rh_ = _nvalue(nt, "Eye Redness Hardness", S("Eye Redness Hardness", 0.06), (-1500, -1010))
        rc_ = _nrgb(nt, "Eye Redness Color", V("Eye Redness Color", (0.47, 0.02, 0.0, 1))[:3], (-1500, -1100))
        sh_r = _nmix(nt, rw, sh_r, rr_, (-1300, -460))
        sh_h = _nmix(nt, rw, sh_h, rh_, (-1300, -550))
        sh_c = _nmix(nt, rw, sh_c, rc_, (-1300, -740))
        _expose(mat, rw)

    # --- eye-local coordinates ---------------------------------------------------------------
    # Exact MM_Eye pixel shader (constant-buffer slots decoded from the uniform-expression set, see FORMAT_NOTES.md):
    # every eye map is addressed through ScaleUVsByCenter(UV, Iris Scale): cs = (UV - 0.5) / Iris Scale, d = |cs|.
    tc = nt.nodes.new("ShaderNodeTexCoord")
    tc.location = (-1300, 300)
    c0 = _nvec(nt, 'SUBTRACT', tc.outputs["UV"], (0.5, 0.5, 0.0), (-1100, 300))
    c = _nvec(nt, 'SCALE', c0, _nmath(nt, 'DIVIDE', 1.0, _nmath(nt, 'MAXIMUM', iris_s, 1e-4, loc=(-1100, 380)),
                                      loc=(-900, 380)), (-700, 300))
    dist = _nvec(nt, 'LENGTH', c, None, (-500, 300))
    suv = _nvec(nt, 'ADD', c, (0.5, 0.5, 0.0), (-500, 200))      # the Iris-Scale-d UV the sclera map is read with

    # --- iris: texture coordinates remapped radially, pupil edge from Pupil Scale ---------------
    # rho = d / Iris Radius (1 at the limbus). p = clamp((1 - rho) * Pupil Scale) (the raw instance value, constant-buffer
    # slot "Pupil Scale"), and the iris map is read at 0.5 + unit_dir * 0.5 * (1 - p): stretched from its own pupil edge out
    # to the limbus, with the texture's centre texel (black) filling the pupil. Visible pupil / iris = 1 - (1 - baked) / Pupil Scale.
    rho = _nmath(nt, 'DIVIDE', dist, _nmath(nt, 'MAXIMUM', iris_r, 1e-4, loc=(-700, 720)), loc=(-500, 700))
    pm = _nmath(nt, 'MULTIPLY', _nmath(nt, 'SUBTRACT', 1.0, rho, loc=(-300, 700)), pupil, clamp=True, loc=(-100, 700))
    tau = _nmath(nt, 'SUBTRACT', 1.0, pm, loc=(100, 700))
    unit = _nvec(nt, 'SCALE', c, _nmath(nt, 'DIVIDE', 0.5, _nmath(nt, 'MAXIMUM', dist, 1e-5, loc=(-300, 560)),
                                       loc=(-100, 560)), (100, 620))
    iris_uv = _nvec(nt, 'ADD', _nvec(nt, 'SCALE', unit, tau, (300, 620)), (0.5, 0.5, 0.0), (500, 620))
    iris_tex = _nimage(nt, ctx, tex("Iris Base Color Map"), False, iris_uv, (900, 700), extend='EXTEND')
    if iris_tex is None:
        iris_tex = _nrgb(nt, "Iris Color (texture missing)", (0.12, 0.14, 0.16), (900, 700))
    # limbus darkening: 1 - min(r_tex * Limbus Scale, 1) ^ Limbus Falloff with r_tex = 0.5 * (1 - p) the radius read in the iris map
    r_tex = _nmath(nt, 'MULTIPLY', tau, 0.5, loc=(300, 480))
    limb = _nmath(nt, 'POWER', _nmath(nt, 'MULTIPLY', r_tex, lim_s, clamp=True, loc=(500, 480)), lim_f, loc=(700, 480))
    bright = _nmath(nt, 'MULTIPLY', iris_b, _nmath(nt, 'SUBTRACT', 1.0, limb, clamp=True, loc=(900, 480)), loc=(1100, 480))
    iris_col = _nvec(nt, 'SCALE', iris_tex, bright, (1100, 600))
    # iris / sclera blend: smoothstep over 0.035 UV just inside the iris radius, t = clamp((IR - d) / 0.035)
    iris_mask = _nrange(nt, dist, iris_r, _nmath(nt, 'SUBTRACT', iris_r, 0.035, loc=(-300, 240)), 0.0, 1.0, smooth=True,
                        loc=(-100, 240))

    # --- sclera: lerp(1, map, Veins Weight) * Sclera Brightness * Sclera Color, then the eye-socket shadow -----------------
    scl_tex = _nimage(nt, ctx, tex("Sclera Base Color Map"), False, suv, (-300, -100), extend='EXTEND')
    if scl_tex is None:
        scl_tex = _nrgb(nt, "Sclera Color (texture missing)", (0.85, 0.85, 0.85), (-300, -100))
    scl = _nmix(nt, veins, (1.0, 1.0, 1.0), scl_tex, (0, -100))
    scl = _nvec(nt, 'SCALE', _nvec(nt, 'MULTIPLY', scl, scl_c, (200, -100)), scl_b, (400, -100))
    # shadow factor s = clamp((1 - d / Shadow Radius) / (1 - Shadow Hardness)); the *whole* colour (iris included) is
    # multiplied by lerp(Shadow Color, 1, s)
    shd = _nmath(nt, 'DIVIDE', _nmath(nt, 'SUBTRACT', 1.0, _nmath(nt, 'DIVIDE', dist, _nmath(nt, 'MAXIMUM', sh_r, 1e-5,
                 loc=(0, -380)), loc=(200, -300)), loc=(400, -300)),
                 _nmath(nt, 'MAXIMUM', _nmath(nt, 'SUBTRACT', 1.0, sh_h, loc=(200, -460)), 1e-5, loc=(400, -460)),
                 clamp=True, loc=(600, -300))
    shadow_mul = _nmix(nt, shd, sh_c, (1.0, 1.0, 1.0), (800, -300))

    # --- combine ---------------------------------------------------------------------------
    base = _nvec(nt, 'MULTIPLY', _nmix(nt, iris_mask, scl, iris_col, (1300, 300)), shadow_mul, (1450, 300))
    nt.links.new(base, bsdf.inputs["Base Color"])
    nt.links.new(_nmix(nt, iris_mask, scl_ro, iris_ro, (1300, 100)), bsdf.inputs["Roughness"])
    spec = _bsdf_in(bsdf, "Specular", "Specular IOR Level")
    if spec is not None:
        nt.links.new(_nmix(nt, iris_mask, scl_sp, iris_sp, (1300, -50)), spec)

    # --- env highlights (TX_FX_EyeHighlights_SixPoint_ENV): the game reflects a six-point softbox on the cornea,
    # giving the bright catchlights (Iris/Sclera Env. Weight: Courtney 1.0, Kate 0.1). The ENV map is a cube map that
    # is not importable, so two of its spots are reproduced as camera-space mirror reflections, drawn as emission.
    # Decompiled MM_Eye shader (see FORMAT_NOTES.md): R = 2(N.V)N - V (world space) is bent by the eye normal map, but the
    # map is flattened to (0,0,1) by lerp(Flatten Normal, 1, iris mask) (at most 5 % bump), so R is the plain mirror vector;
    # the cube is sampled at R rotated about 'Env. Rotation Axis' by 'Env. Rotation' (0 for every instance seen), weighted
    # lerp(Sclera Env., Iris Env., iris mask) and faded with distance (1 - min(d / 256 cm, 1)). When the cube file is in the
    # Content folder it is decoded (six soft spots in world space, see below); otherwise two camera-space spots fitted to
    # screenshots stand in for it (the screenshot fit already contains the distance fade of the game camera).
    iris_env = S("Iris Env. Weight", 0.5)
    env_w = _nvalue(nt, "Iris Env. Weight", iris_env, (-1500, 1000))
    _expose(mat, env_w)
    geo = nt.nodes.new("ShaderNodeNewGeometry")
    geo.location = (-1300, -1200)
    n_cam = nt.nodes.new("ShaderNodeVectorTransform")
    n_cam.vector_type, n_cam.convert_from, n_cam.convert_to = 'NORMAL', 'WORLD', 'CAMERA'
    n_cam.location = (-1100, -1200)
    nt.links.new(geo.outputs["Normal"], n_cam.inputs["Vector"])
    v_cam = nt.nodes.new("ShaderNodeVectorTransform")
    v_cam.vector_type, v_cam.convert_from, v_cam.convert_to = 'VECTOR', 'WORLD', 'CAMERA'
    v_cam.location = (-1100, -1350)
    nt.links.new(geo.outputs["Incoming"], v_cam.inputs["Vector"])
    nn = _nvec(nt, 'NORMALIZE', n_cam.outputs["Vector"], None, (-900, -1200))
    vv = _nvec(nt, 'SCALE', _nvec(nt, 'NORMALIZE', v_cam.outputs["Vector"], None, (-1000, -1350)), -1.0,
               (-900, -1350))                       # Geometry "Incoming" points away from the viewer
    ndv = _nvec(nt, 'DOT_PRODUCT', nn, vv, (-700, -1250))
    refl = _nvec(nt, 'SUBTRACT', _nvec(nt, 'SCALE', nn, _nmath(nt, 'MULTIPLY', ndv, 2.0, loc=(-500, -1300)),
                                       (-300, -1250)), vv, (-100, -1250))
    spots = None
    for dx, dy, dz, w_, k in ((-0.34, 0.36, 0.87, 1.0, 0.9987), (0.32, -0.20, 0.92, 0.45, 0.9993)):
        d = _nvec(nt, 'NORMALIZE', (dx, dy, dz), None, (100, -1250 - 200 * w_))
        dot = _nvec(nt, 'DOT_PRODUCT', refl, d, (300, -1250 - 200 * w_))
        sp = _nmath(nt, 'MULTIPLY', _nrange(nt, dot, k - 0.0012, k + 0.0006, 0.0, 1.0, smooth=True,
                                            loc=(500, -1250 - 200 * w_)), w_, loc=(700, -1250 - 200 * w_))
        spots = sp if spots is None else _nmath(nt, 'ADD', spots, sp, clamp=True, loc=(900, -1300))
    # Real cube map (when TX_FX_EyeHighlights_SixPoint_ENV is in the Content folder): four soft spots in UE WORLD space
    # (+X, -X, -Y, +Z faces). Sampled in world space like the game, so the catchlights depend on which way the character
    # faces; 'Env. Rotation (deg)' turns the cube about Z (the game's own Env. Rotation parameter) and
    # 'Env: Real Cube (0/1)' blends between the screenshot-fitted camera spots (0, default) and the cube (1).
    env_tex = tex("Env. Map")
    env_mode = None
    env_img = ctx.get_env_equirect(env_tex[0], env_tex[1]) if env_tex else None
    if env_img is not None:
        # Geometry Normal / Incoming are already world space
        nwv = _nvec(nt, 'NORMALIZE', geo.outputs["Normal"], None, (-900, -1700))
        vw = _nvec(nt, 'SCALE', _nvec(nt, 'NORMALIZE', geo.outputs["Incoming"], None, (-1000, -1850)), -1.0, (-900, -1850))
        ndv_w = _nvec(nt, 'DOT_PRODUCT', nwv, vw, (-700, -1750))
        refl_w = _nvec(nt, 'SUBTRACT', _nvec(nt, 'SCALE', nwv, _nmath(nt, 'MULTIPLY', ndv_w, 2.0, loc=(-500, -1800)),
                                             (-300, -1750)), vw, (-100, -1750))
        # Orientation of the cube relative to the character. The cube is fixed in the game's world, so catchlights
        # depend on which way the eye faces. These Euler angles (XYZ, degrees) are solved so that a character facing the
        # camera (Blender front view) shows the two bright spots of the cube (peaks 1.21 / 0.53) where the game close-ups
        # of Kate and Courtney show their two catchlights; change them to turn the lighting around the character.
        ori = []
        for i, (ax_, dv) in enumerate((("X", -58.3), ("Y", -14.67), ("Z", 30.26))):
            nv = _nvalue(nt, "Env. Orientation %s (deg)" % ax_, dv, (-300, -2000 - 90 * i))
            _expose(mat, nv)
            ori.append(_nmath(nt, 'RADIANS', nv, loc=(-100, -2000 - 90 * i)))
        comb = nt.nodes.new("ShaderNodeCombineXYZ")
        comb.location = (100, -2000)
        for i_, o_ in enumerate(ori):
            nt.links.new(o_, comb.inputs[i_])
        rot0 = nt.nodes.new("ShaderNodeVectorRotate")
        rot0.rotation_type = 'EULER_XYZ'
        rot0.location = (300, -1800)
        nt.links.new(refl_w, rot0.inputs["Vector"])
        nt.links.new(comb.outputs["Vector"], rot0.inputs["Rotation"])
        yaw = _nvalue(nt, "Env. Rotation (deg)", 0.0, (-300, -1900))     # the game's own Env. Rotation (about Z)
        _expose(mat, yaw)
        rot = nt.nodes.new("ShaderNodeVectorRotate")
        rot.rotation_type = 'Z_AXIS'
        rot.location = (500, -1800)
        nt.links.new(rot0.outputs["Vector"], rot.inputs["Vector"])
        _feed(nt, rot.inputs["Angle"], _nmath(nt, 'RADIANS', yaw, loc=(-100, -1900)))
        envn = nt.nodes.new("ShaderNodeTexEnvironment")
        envn.image, envn.label, envn.location = env_img, "Env. Map (TextureCube)", (700, -1800)
        envn.interpolation = 'Linear'
        nt.links.new(rot.outputs["Vector"], envn.inputs["Vector"])
        bw = nt.nodes.new("ShaderNodeRGBToBW")
        bw.location = (500, -1800)
        nt.links.new(envn.outputs["Color"], bw.inputs["Color"])
        mode = _nvalue(nt, "Env: Real Cube (0/1)", 1.0, (900, -1950))
        env_mode = mode
        _expose(mat, mode)
        # cube peaks are ~1.2 where the fitted spots peaked at 1.0
        spots = _nmix(nt, mode, spots, _nmath(nt, 'DIVIDE', bw.outputs["Val"], 1.2, loc=(900, -1800)), (1100, -1850))
    # Kate's 0.1 still shows a small catchlight in game, so keep a floor under the weight
    catch = _nmath(nt, 'MULTIPLY', _nmath(nt, 'MULTIPLY', spots, iris_mask, loc=(1100, -1300)),
                   _nmath(nt, 'MULTIPLY', _nmath(nt, 'ADD', env_w, 0.35, loc=(900, -1450)), 6.0, loc=(1100, -1450)),
                   loc=(1300, -1350))
    if env_mode is not None:
        # game: weight = lerp(Sclera Env. Weight, Iris Env. Weight, iris mask); the sclera reflects the same cube
        scl_w = _nvalue(nt, "Sclera Env. Weight", S("Sclera Env. Weight", 0.3), (-1500, 1100))
        _expose(mat, scl_w)
        scl_catch = _nmath(nt, 'MULTIPLY', _nmath(nt, 'MULTIPLY', spots, _nmath(nt, 'SUBTRACT', 1.0, iris_mask, clamp=True,
                                                                                loc=(1100, -1700)), loc=(1300, -1700)),
                           _nmath(nt, 'MULTIPLY', _nmath(nt, 'MULTIPLY', scl_w, env_mode, loc=(1100, -1800)), 6.0,
                                  loc=(1300, -1800)), loc=(1500, -1750))
        catch = _nmath(nt, 'ADD', catch, scl_catch, loc=(1500, -1350))
    ecol = _bsdf_in(bsdf, "Emission Color", "Emission")
    estr = _bsdf_in(bsdf, "Emission Strength")
    if ecol is not None and estr is not None:
        # iris "caustic" lift. The deferred-light shader (GlobalShaderCache, MSM_Eye = case 9) lights the iris with
        #   diffuse = lerp(N.L, (I.L) * (0.8 + 0.2 (P + 1) (C.L)^P), IrisMask),  P = 12 - 11 (I.L),  C = normalize(lerp(I, -N, k)),
        # I = the iris-plane normal written to the G-buffer, k = clamp(Iris Caustics) * IrisMask (the clamped value is the
        # G-buffer Metallic channel, read by the light as the caustic weight). The iris is lit like a flat disc (I.L, no
        # sphere falloff) with a caustic glow of up to 0.8 + 0.2 (P + 1). Blender has no per-light hook for this, so a little
        # self-illumination of the iris colour, scaled by the same clamped value and by the light pass's own iris mask
        # (a wider smoothstep over 0.045 UV than the colour mask's 0.035), stands in for it. Catchlights are added on top.
        lit_mask = _nrange(nt, dist, iris_r, _nmath(nt, 'SUBTRACT', iris_r, 0.045, loc=(-300, 140)), 0.0, 1.0, smooth=True,
                           loc=(-100, 140))
        lift = _nmath(nt, 'MULTIPLY', lit_mask, max(0.0, min(S("Iris Caustics", 0.0), 1.0)) * 0.10, loc=(1300, -1500))
        ecol_src = _nmix(nt, _nmath(nt, 'MINIMUM', catch, 1.0, loc=(1500, -1400)), iris_col, (1.0, 1.0, 1.0),
                         (1500, -1500))
        nt.links.new(ecol_src, ecol)
        nt.links.new(_nmath(nt, 'ADD', lift, catch, loc=(1500, -1600)), estr)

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


def build_legacy_npc_material(ctx, mat, params):
    """EP1-era NPC shaders (Simple_CH_NPC_Body_Cubemap / _Head_Cubemap, MSM_Cloth) used by e.g. the
    wheelchair / bed Chloe meshes. Parameters: Diffusemap (colour), NormalMap+Roughness (normal),
    RoughnessMap, SpecularColorMap, 'RGB Mask_...' (names list the R,G,B channels: B = skin, G = emissive on
    the body), Specular Multiplier, SSS Color (head). The parent graph isn't available; this is a mapping."""
    nt = mat.node_tree
    bsdf = _new_bsdf(nt)
    S, V, T = _lookup(params)
    tc = nt.nodes.new("ShaderNodeTexCoord")
    tc.location = (-1000, 200)
    uv = tc.outputs["UV"]
    base = _nimage(nt, ctx, T("Diffusemap"), False, uv, (-700, 500))
    if base is not None:
        nt.links.new(base, bsdf.inputs["Base Color"])
    else:
        bsdf.inputs["Base Color"].default_value = (0.55, 0.45, 0.4, 1.0)
    rough = _nimage(nt, ctx, T("RoughnessMap"), True, uv, (-700, 150))
    if rough is not None:
        r, _g, _b = _nsep(nt, rough, (-420, 150))
        nt.links.new(r, bsdf.inputs["Roughness"])
    else:
        bsdf.inputs["Roughness"].default_value = 0.6
    nrm = _nimage(nt, ctx, T("NormalMap+Roughness"), True, uv, (-700, -250))
    if nrm is not None:
        _nnormal(nt, ctx, nrm, 1.0, bsdf, (-300, -250))
    spec = _bsdf_in(bsdf, "Specular", "Specular IOR Level")
    sm = S("Specular Multiplier", 1.0)
    smap = _nimage(nt, ctx, T("SpecularColorMap"), True, uv, (-700, -600))
    if spec is not None:
        if smap is not None:
            sr, _sg, _sb = _nsep(nt, smap, (-420, -600))
            nt.links.new(_nmath(nt, 'MULTIPLY', sr, 0.5 * sm, clamp=True, loc=(-200, -600)), spec)
        else:
            spec.default_value = min(0.5 * sm, 1.0)
    mask_key = next((k for k in params["tex"] if k.lower().startswith("rgb mask")), None)
    mask = _nimage(nt, ctx, params["tex"].get(mask_key), True, uv, (-700, -950)) if mask_key else None
    sss_col = V("SSS Color", None)
    if sss_col is not None:                      # head: skin mask (B) drives a little subsurface
        sw = _bsdf_in(bsdf, "Subsurface", "Subsurface Weight")
        sc = _bsdf_in(bsdf, "Subsurface Color")
        rad = _bsdf_in(bsdf, "Subsurface Radius")
        if sc is not None:
            sc.default_value = (sss_col[0], sss_col[1], sss_col[2], 1.0)
        if rad is not None:
            rad.default_value = (sss_col[0], sss_col[1], sss_col[2])
        if sw is not None:
            if mask is not None:
                _mr, _mg, mb = _nsep(nt, mask, (-420, -950))
                nt.links.new(_nmath(nt, 'MULTIPLY', mb, 0.1, loc=(-200, -950)), sw)
            else:
                sw.default_value = 0.05
    elif mask is not None:                       # body: G = emissive mask (tubing lights etc.), B = skin
        _mr, mg, _mb = _nsep(nt, mask, (-420, -950))
        em = _bsdf_in(bsdf, "Emission Strength")
        ec = _bsdf_in(bsdf, "Emission Color", "Emission")
        if em is not None and ec is not None and base is not None:
            nt.links.new(base, ec)
            nt.links.new(_nmath(nt, 'MULTIPLY', mg, 0.5, loc=(-200, -950)), em)
    return mat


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

    mtex = T("Mask Texture")
    if mtex and "blank" in mtex[0].lower():
        mtex = None                                          # TX_Blank_MRO placeholder = no mask
    mask = _nimage(nt, ctx, mtex, True, uv, (-700, 0))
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


def _img_channel_mean(img, ch=None):
    """Mean of an image's colour (ch=None) or one channel (0-2), used to reject all-black placeholder-like maps."""
    try:
        w, h = img.size[0], img.size[1]
        step = max(1, (w * h) // 65536)
        a = np.empty(w * h * 4, np.float32)
        img.pixels.foreach_get(a)
        a = a.reshape(-1, 4)[::step]
        return float(a[:, :3].mean() if ch is None else a[:, ch].mean())
    except Exception:
        return 1.0


def _skin_fill(img):
    """Texture atlases (CH_M_Joyce*_Body_D) have black unpainted background, and the finger tips / pads of the
    skin UVs reach into it. Returns (black fraction, mean skin colour of the painted texels) so those texels can be
    filled with a plain skin tone."""
    try:
        w, h = img.size[0], img.size[1]
        step = max(1, (w * h) // 262144)
        a = np.empty(w * h * 4, np.float32)
        img.pixels.foreach_get(a)
        a = a[:].reshape(-1, 4)[::step, :3]
        mx = a.max(axis=1)
        black = float((mx < 0.01).mean())
        sk = a[(a[:, 0] > a[:, 1]) & (a[:, 1] > a[:, 2]) & (a[:, 0] > 0.15)]
        col = sk.mean(axis=0) if len(sk) > 50 else np.array([0.5, 0.3, 0.22], np.float32)
        lin = np.where(col <= 0.04045, col / 12.92, ((col + 0.055) / 1.055) ** 2.4)   # pixels are sRGB-encoded bytes
        return black, tuple(float(x) for x in lin)
    except Exception:
        return 0.0, (0.21, 0.07, 0.04)


def _dilate_atlas(img, passes=10):
    """Copy of an atlas texture whose unpainted (black / dark-fringe) texels take the colour of the nearest painted
    ones, like the padding a texture baker adds. Without it bilinear filtering draws dark lines along UV island
    edges (hand seams, finger tips)."""
    try:
        w, h = img.size[0], img.size[1]
        a = np.empty(w * h * 4, np.float32)
        img.pixels.foreach_get(a)
        a = a.reshape(h, w, 4)
        painted = a[:, :, :3].max(axis=2) > 0.12
        er = painted.copy()                       # erode one texel: edge texels are blended with the black background
        er[1:] &= painted[:-1]; er[:-1] &= painted[1:]; er[:, 1:] &= painted[:, :-1]; er[:, :-1] &= painted[:, 1:]
        painted = er
        rgb = a[:, :, :3].copy()
        rgb[~painted] = 0.0
        for _ in range(passes):
            wgt = painted.astype(np.float32)
            acc = np.zeros_like(rgb)
            cnt = np.zeros(wgt.shape, np.float32)
            for dy, dx in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                acc += np.roll(rgb * wgt[:, :, None], (dy, dx), (0, 1))
                cnt += np.roll(wgt, (dy, dx), (0, 1))
            grow = (~painted) & (cnt > 0)
            rgb[grow] = acc[grow] / cnt[grow][:, None]
            painted = painted | grow
        out = a.copy()
        out[:, :, :3] = np.where(painted[:, :, None], rgb, a[:, :, :3])
        new = bpy.data.images.new(img.name + "_padded", w, h, alpha=False)
        new.pixels.foreach_set(out.ravel())
        new.colorspace_settings.name = img.colorspace_settings.name
        new.pack()
        return new
    except Exception as e:
        print("[uasset] atlas padding failed:", e)
        return None


def build_skin_material(ctx, mat, params):
    """MM_Skin / MM_SkinWithWrinkles_Hero, MSM_PreintegratedSkin (skin, head, teeth)."""
    nt = mat.node_tree
    bsdf = _new_bsdf(nt)
    S, V, T = _lookup(params)
    tc = nt.nodes.new("ShaderNodeTexCoord")
    tc.location = (-1000, 200)
    uv = tc.outputs["UV"]

    base = _nimage(nt, ctx, T("Base Color Map"), False, uv, (-700, 500))
    if base is not None and hasattr(base, "node") and base.node.image is not None:
        blk, fill = _skin_fill(base.node.image)
        if 0.08 < blk < 0.9:                  # an atlas with an unpainted black background: fill those texels
            pad = _dilate_atlas(base.node.image)
            if pad is not None:
                base.node.image = pad
            r_, g_, b_ = _nsep(nt, base, (-560, 560))
            mxv = _nmath(nt, 'MAXIMUM', _nmath(nt, 'MAXIMUM', r_, g_, loc=(-420, 560)), b_, loc=(-280, 560))
            painted = _nmath(nt, 'MULTIPLY', _nmath(nt, 'SUBTRACT', mxv, 0.01, loc=(-140, 560)), 60.0,
                             clamp=True, loc=(0, 560))
            base = _nmix(nt, painted, _nrgb(nt, "Skin fill (unpainted texels)", fill, (-300, 700)), base, (150, 560))
    if base is None:
        is_teeth = any("teeth" in (v[0] or "").lower() for v in params["tex"].values() if v)
        base = _nrgb(nt, "Base Color (texture missing)", (0.8, 0.75, 0.66) if is_teeth else (0.55, 0.38, 0.3),
                     (-700, 500))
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
        if ao is not None and _img_channel_mean(ao.node.image if hasattr(ao, "node") else None) < 0.05:
            ao = None                                  # an all-black AO map would blacken the whole material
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

    mask_tex = T("Spec/Rough/SS Mask Map")
    if mask_tex and "blank" in mask_tex[0].lower():
        mask_tex = None                    # TX_Blank_MRO: the "no mask" placeholder; as a map it gives zero roughness/specular
    mask = _nimage(nt, ctx, mask_tex, True, uv, (-700, -100))
    if mask is not None and sel is not None:
        alt = _nimage(nt, ctx, T("SRSMap_Alternate"), True, uv, (-700, -250))
        if alt is not None:
            mask = _nmix(nt, sel, mask, alt, (-560, -100))
    if mask is not None:
        r, g, b = _nsep(nt, mask, (-420, -100))             # ASSUMED packing: R specular, G roughness, B SS
        mimg = mask.node.image if hasattr(mask, "node") else None
        spec = _bsdf_in(bsdf, "Specular", "Specular IOR Level")
        if _sw(params, "Use Specular Map") and spec is not None:
            nt.links.new(r, spec)
        # a black roughness channel means a mirror finish (black teeth/skin); keep the default instead
        if _sw(params, "Use Roughness Map") and (mimg is None or _img_channel_mean(mimg, 1) >= 0.05):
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


_STRAND_B64 = (
    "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"
)


def _strand_image(ctx, tex):
    """TX_DefaultHair_Strand_M (tileable vertical-streak map, 512x512 DXT1, mean 0.43). Taken from the game files
    when available, else the 256x256 copy embedded in this add-on."""
    img = ctx.get_image(tex[0], tex[1], True) if tex else None
    if img is not None:
        return img
    img = bpy.data.images.get("UE_DefaultHair_Strand_M")
    if img is None:
        import base64
        g = np.frombuffer(zlib.decompress(base64.b64decode("".join(_STRAND_B64))), np.uint8).astype(np.float32) / 255.0
        px = np.empty((256 * 256, 4), np.float32)
        px[:, :3] = g[:, None]
        px[:, 3] = 1.0
        img = bpy.data.images.new("UE_DefaultHair_Strand_M", 256, 256)
        img.pixels.foreach_set(px.ravel())
        img.pack()
        try:
            img.colorspace_settings.name = 'Non-Color'
        except Exception:
            pass
    return img


HAIR_ROOT_DARK = 0.85                         # root / occlusion darkening strength (0..1)
HAIR_SPEC_SCALE = 0.5                         # UE hair spec is a narrow white lobe; Blender's broad highlight needs less
HAIR_TT_MIX, HAIR_SAT, HAIR_VAL = 1.0, 1.0, 0.8      # sqrt-lobe mix, saturation, value (calibration)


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
    # Colour: the game's base-pass shader writes BaseColor = clamp(lerp(map, luma, Desat)) and the hair lighting then uses
    # it as   diffuse x (1 - Scatter)  +  sqrt(BaseColor) x Scatter x (TT lobe)  +  white R lobe  +  BaseColor^(0.8 / cos) x
    # second specular (TRT) (decompiled MM_Hair pixel shader, FORMAT_NOTES.md "Max's hair"). Scatter = clamp(Scatter Weight x strand).
    # The maps are dark, saturated orange-browns (Max 82,51,25) and the transmitted lobe takes their square root, which is
    # why the hair looks light and muted in game; Blender's Principled BSDF has no such lobe, so the base colour fed to it is
    # lerp(BaseColor, sqrt(BaseColor), Scatter).
    desat = S("Desat", 0.0)
    # exact shader step first: colour = clamp(lerp(colour, dot(colour, (0.3, 0.59, 0.11)), Desat), 0, 1)
    luma = _nvec(nt, 'DOT_PRODUCT', base, (0.3, 0.59, 0.11), (-700, 300))
    base = _nmix(nt, _nvalue(nt, "Desat", desat, (-700, 200)), base, _nvec(nt, 'SCALE', (1.0, 1.0, 1.0), luma, (-500, 300)),
                 (-300, 300))
    hair_base = base

    # Strand map (TX_DefaultHair_Strand_M): vertical streaks, mean 0.43. MM_Hair samples it per channel with its
    # own tiling (Tile Strand UVs (X)) and exponent (Strand Power (X)), gated by 'Enable Strand Map for X'.
    # Streaks run along V, matching the hair's strand direction.
    strand_img = _strand_image(ctx, T("Strand Map"))
    strand_cache = {}

    def strand(kind, tile_name, power_name, enable_name, loc):
        """Strand factor s = 1 - (1 - tex)^Power (decompiled MM_Hair pixel shader), as a value socket, or None when
        disabled. Mean about 0.43 for power 1."""
        if not _sw(params, enable_name, True):
            return None
        tile, power = S(tile_name, 1.0), S(power_name, 1.0)
        key = (tile, power)
        if key in strand_cache:
            return strand_cache[key]
        mp = nt.nodes.new("ShaderNodeMapping")
        mp.location = (loc[0] - 400, loc[1])
        mp.inputs["Scale"].default_value = (tile, tile, 1.0)
        nt.links.new(uv, mp.inputs["Vector"])
        im = nt.nodes.new("ShaderNodeTexImage")
        im.image, im.label, im.location, im.extension = strand_img, "Strand Map x%g" % tile, loc, 'REPEAT'
        nt.links.new(mp.outputs["Vector"], im.inputs["Vector"])
        sep = nt.nodes.new("ShaderNodeSeparateColor") if hasattr(bpy.types, "ShaderNodeSeparateColor") \
            else nt.nodes.new("ShaderNodeSeparateRGB")
        sep.location = (loc[0] + 200, loc[1])
        nt.links.new(im.outputs["Color"], sep.inputs[0])
        r = sep.outputs[0]
        if abs(power - 1.0) > 1e-3:
            inv = _nmath(nt, 'SUBTRACT', 1.0, r, clamp=True, loc=(loc[0] + 380, loc[1]))
            inv = _nmath(nt, 'POWER', inv, power, loc=(loc[0] + 560, loc[1]))
            norm = _nmath(nt, 'SUBTRACT', 1.0, inv, clamp=True, loc=(loc[0] + 740, loc[1]))
        else:
            norm = r
        strand_cache[key] = norm
        return norm

    rmin, rmax = S("Roughness (Min)", 0.38), S("Roughness (Max)", 1.0)
    # Roughness = lerp(Min, Max, s) (shader: fma(s, Max - Min, Min)); s is the strand factor above
    st_r = strand("r", "Tile Strand UVs (Roughness)", "Strand Power (Roughness)", "Enable Strand Map for Roughness",
                  (-1400, -700))
    mid = 0.5 * (rmin + rmax)
    if st_r is not None:
        nt.links.new(_nmix(nt, st_r, rmin, rmax, (-60, -700)), bsdf.inputs["Roughness"])
    else:
        bsdf.inputs["Roughness"].default_value = rmin + 0.43 * (rmax - rmin)
    spec = _bsdf_in(bsdf, "Specular", "Specular IOR Level")
    sw = max(S("Specular Weight", 0.5), 0.0)       # shader: Specular = clamp(s * Specular Weight, 0, 1)
    if spec is not None:                         # parameter default 0.5 == Blender default 0.5
        st_s = strand("s", "Tile Strand UVs (Specular)", "Strand Power (Specular)", "Enable Strand Map for Specular",
                      (-1400, -1100))
        if st_s is not None:
            nt.links.new(_nmath(nt, 'MULTIPLY', st_s, sw, clamp=True, loc=(-60, -1100)), spec)
        else:
            spec.default_value = min(sw, 1.0)
    w2 = S("Second Specular Weight", 0.0)        # second lobe -> clearcoat (0.25 scale is my choice)
    cw, cr = _bsdf_in(bsdf, "Clearcoat", "Coat Weight"), _bsdf_in(bsdf, "Clearcoat Roughness", "Coat Roughness")
    if cw is not None and w2 > 0:
        # shader: second specular = clamp(s_specular * Second Specular Weight, 0, 1) when its strand map is enabled
        # (it reuses the specular strand factor), else clamp(weight); x0.04 is the calibration against the game
        st_2 = strand("s", "Tile Strand UVs (Specular)", "Strand Power (Specular)", "Enable Strand Map for Second Specular",
                      (-1400, -1100))
        if st_2 is not None:
            nt.links.new(_nmath(nt, 'MULTIPLY', _nmath(nt, 'MULTIPLY', st_2, w2, clamp=True, loc=(-260, -1200)), 0.04,
                                loc=(-60, -1200)), cw)
        else:
            cw.default_value = min(w2, 1.0) * 0.04
        if cr is not None:
            cr.default_value = S("Second Specular Roughness", 0.38)
    # MSM_Hair: the specular lobe runs ALONG the strand (Tangent A = (0,1,0) -> the mesh's V direction, measured:
    # strands run along V in UV space). Blender's anisotropic tangent comes from the UV Tangent node (= U
    # direction), so the anisotropic rotation turns it 90 degrees onto V.
    an = _bsdf_in(bsdf, "Anisotropic")
    if an is not None:
        an.default_value = 0.75
        ar = _bsdf_in(bsdf, "Anisotropic Rotation")
        if ar is not None:
            ar.default_value = 0.25
        tg = _bsdf_in(bsdf, "Tangent")
        if tg is not None:
            tn = nt.nodes.new("ShaderNodeTangent")
            tn.direction_type = 'UV_MAP'
            tn.location = (-300, -700)
            try:
                tn.uv_map = ctx.uv_name if getattr(ctx, "uv_name", None) else ""
            except Exception:
                pass
            nt.links.new(tn.outputs["Tangent"], tg)
    # Scatter Weight (MSM_Hair 'Metallic' pin): light transmitted through the strands -> soft warm sheen
    sc = S("Scatter Weight", 0.0)
    st_c0 = strand("c", "Tile Strand UVs (Scatter)", "Strand Power (Scatter)", "Enable Strand Map for Scatter",
                   (-1400, -1500))
    if st_c0 is not None:
        scat = _nmath(nt, 'MULTIPLY', st_c0, sc, clamp=True, loc=(-60, -1700))
    else:
        scat = min(max(sc, 0.0), 1.0)
    tt = _nvec(nt, 'POWER', hair_base, (0.5, 0.5, 0.5), (-500, 300))
    eff = _nmix(nt, _nmath(nt, 'MULTIPLY', scat, _nvalue(nt, "Scatter Mix (TT lobe)", HAIR_TT_MIX, (-300, 150)),
                           loc=(-100, 150)), hair_base, tt, (100, 300))
    hs = nt.nodes.new("ShaderNodeHueSaturation")
    hs.label, hs.name, hs.location = "Hair Saturation / Value (calibration)", "Hair Calibration", (300, 300)
    hs.inputs["Saturation"].default_value = HAIR_SAT
    hs.inputs["Value"].default_value = HAIR_VAL
    # Dark roots. The material has no root term (Max's instance has no AO Weight / AO map; the base-pass shader only outputs the
    # colour above): the dark crown, parting and inner layers seen in game are the engine's ambient occlusion of the hair cards. The importer
    # bakes a geometric occlusion of every hair vertex against the head, hat and other cards into the 'ue_hair_occ' attribute (0 open ..
    # 1 occluded) and the material turns it into  1 - Root Darkening x smoothstep(occlusion).
    mat["ue_hair"] = True
    occ_n = nt.nodes.new("ShaderNodeAttribute")
    occ_n.attribute_type, occ_n.attribute_name, occ_n.location = 'GEOMETRY', "ue_hair_occ", (300, 560)
    r_str = _nvalue(nt, "Root Darkening", HAIR_ROOT_DARK, (100, 560))
    occ_s = _nrange(nt, occ_n.outputs["Fac"], 0.0, 1.0, 0.0, 1.0, smooth=True, loc=(500, 560))
    ramp = _nmath(nt, 'SUBTRACT', 1.0, _nmath(nt, 'MULTIPLY', occ_s, r_str, loc=(700, 560)), clamp=True, loc=(900, 500))
    _expose(mat, r_str)
    rooted = _nvec(nt, 'SCALE', eff, ramp, (500, 300))
    nt.links.new(rooted, hs.inputs["Color"])
    nt.links.new(hs.outputs["Color"], bsdf.inputs["Base Color"])
    shw, sht = _bsdf_in(bsdf, "Sheen Weight", "Sheen"), _bsdf_in(bsdf, "Sheen Tint")
    if shw is not None and sc > 0:
        st_c = st_c0
        if st_c is not None:
            # strand factor averages 0.43, so /0.43 keeps the previously calibrated mean sheen
            nt.links.new(_nmath(nt, 'MULTIPLY', st_c, min(sc * 0.08, 0.5) / 0.43, clamp=True, loc=(-60, -1500)), shw)
        else:
            shw.default_value = min(sc * 0.08, 0.5)
        if sht is not None and getattr(sht, "type", "") == 'RGBA':
            sht.default_value = (1.0, 1.0, 1.0, 1.0)   # neutral: a warm tint made light hair far too orange
        elif sht is not None:
            sht.default_value = 0.0
    # the occlusion dims the reflections as well: multiply the specular level by the same root ramp
    spec_in = _bsdf_in(bsdf, "Specular", "Specular IOR Level")
    if spec_in is not None:
        link = next((l for l in nt.links if l.to_socket == spec_in), None)
        if link is not None:
            src = link.from_socket
            nt.links.remove(link)
        else:
            src = spec_in.default_value
        nt.links.new(_nmath(nt, 'MULTIPLY', _nmath(nt, 'MULTIPLY', src, ramp, loc=(1300, -1100)), HAIR_SPEC_SCALE, loc=(1500, -1100)), spec_in)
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
                   "mm_skinwithwrinkles_hero_altdiffuse": "skin",
                   "mm_paintsplat_head": "skin",    # Dark Room paint variant: same skin inputs + paint overlay (AnimationProgress) "mm_characterbody": "cloth",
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
    if any(k.lower() == "diffusemap" for k in params["tex"]) and \
            (params.get("root") or "").lower().startswith("simple_ch_npc"):
        return "legacy_npc"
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
    builder = {"legacy_npc": build_legacy_npc_material, "eye": build_eye_material, "hair": build_hair_material, "skin": build_skin_material,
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


# Eye instances decoded from the game files (MI_*_Eye on MM_Eye, same shader permutation). Used when the instance .uasset is
# not found under the Content folder; scalars are in the order of the MM_Eye parameter list. (scalar, vector, texture package)
EYE_PRESETS = {
    'mi_max01_eye': {
        'scalar': {'AO Weight': 0.6, 'Eye Redness Hardness': 0.06, 'Eye Redness Radius ': 0.314, 'Flatten Normal': 0.95, 'Iris Brightness': 0.8, 'Iris Caustics': 1.0, 'Iris Depth': 0.9, 'Iris Env. Weight': 0.3, 'Iris Radius': 0.16, 'Iris Roughness': 0.1, 'Iris Scale': 1.0, 'Iris Specularity': 0.68, 'Limbus Falloff': 4.0, 'Limbus Scale': 1.8, 'Normal UV Scale': 2.4, 'Pupil Scale': 0.72, 'RefractionDepthBias': 0.0, 'Sclera Brightness': 0.9, 'Sclera Env. Weight': 0.12, 'Sclera Rougness': 0.1, 'Sclera Shadow Hardness': 0.345133, 'Sclera Shadow Radius': 0.38, 'Sclera Specularity': 0.3, 'Veins Weight': 0.6},
        'vec': {'Env. Rotation Axis': (0.0, 0.0, 1.0, 1.0), 'Eye Redness Color': (0.46875, 0.020902, 0.0, 1.0), 'Sclera Color': (0.453125, 0.391507, 0.391507, 1.0), 'Sclera Shadow Color': (0.23, 0.083042, 0.031906, 1.0)},
        'tex': {'Env. Map': ('TX_FX_EyeHighlights_SixPoint_ENV', '/Game/SirenBaseMaterials/DefaultTextures/TX_FX_EyeHighlights_SixPoint_ENV'), 'Iris Base Color Map': ('T_Max01_Eye', '/Game/Char/Max/Tex/Max01/T_Max01_Eye'), 'Normal Map': ('TX_DefaultEye_Wet_N', '/Game/SirenBaseMaterials/DefaultTextures/TX_DefaultEye_Wet_N'), 'Sclera Base Color Map': ('TX_DefaultEye_Sclera_BC', '/Game/SirenBaseMaterials/DefaultTextures/TX_DefaultEye_Sclera_BC')},
        'static': {'Use Secondary Environment': True, 'Enable Eye Redness': False}, 'shading': 'MSM_Eye', 'root': 'MM_Eye', 'twosided': False, 'blend': 'BLEND_Opaque', 'clip': 0.33329999446868896},
    'mi_chloe01_eye': {
        'scalar': {'AO Weight': 0.6, 'Eye Redness Hardness': 0.06, 'Eye Redness Radius ': 0.314, 'Flatten Normal': 0.95, 'Iris Brightness': 1.0, 'Iris Caustics': 0.2, 'Iris Depth': 0.9, 'Iris Env. Weight': 0.15, 'Iris Radius': 0.168, 'Iris Roughness': 0.05, 'Iris Scale': 1.0, 'Iris Specularity': 0.676, 'Limbus Falloff': 4.175219, 'Limbus Scale': 1.8, 'Normal UV Scale': 2.4, 'Pupil Scale': 0.68, 'RefractionDepthBias': 0.0, 'Sclera Brightness': 0.7, 'Sclera Env. Weight': 0.15, 'Sclera Rougness': 0.05, 'Sclera Shadow Hardness': 0.5, 'Sclera Shadow Radius': 0.39, 'Sclera Specularity': 0.35, 'Veins Weight': 0.6},
        'vec': {'Env. Rotation Axis': (0.0, 0.0, 1.0, 1.0), 'Eye Redness Color': (0.46875, 0.020902, 0.0, 1.0), 'Sclera Color': (0.55, 0.532811, 0.532811, 1.0), 'Sclera Shadow Color': (0.23, 0.083042, 0.031906, 1.0)},
        'tex': {'Env. Map': ('TX_FX_EyeHighlights_SixPoint_ENV', '/Game/SirenBaseMaterials/DefaultTextures/TX_FX_EyeHighlights_SixPoint_ENV'), 'Iris Base Color Map': ('T_Chloe01_Eye', '/Game/Char/Chloe/Tex/Chloe01/T_Chloe01_Eye'), 'Normal Map': ('TX_DefaultEye_Wet_N', '/Game/SirenBaseMaterials/DefaultTextures/TX_DefaultEye_Wet_N'), 'Sclera Base Color Map': ('TX_DefaultEye_Sclera_BC', '/Game/SirenBaseMaterials/DefaultTextures/TX_DefaultEye_Sclera_BC')},
        'static': {'Use Secondary Environment': True, 'Enable Eye Redness': False}, 'shading': 'MSM_Eye', 'root': 'MM_Eye', 'twosided': False, 'blend': 'BLEND_Opaque', 'clip': 0.33329999446868896},
    'mi_joyce01_eye': {
        'scalar': {'AO Weight': 0.6, 'Eye Redness Hardness': 0.06, 'Eye Redness Radius ': 0.314, 'Flatten Normal': 0.95, 'Iris Brightness': 1.0, 'Iris Caustics': 21.783548, 'Iris Depth': 1.2, 'Iris Env. Weight': 0.3, 'Iris Radius': 0.175, 'Iris Roughness': 0.1, 'Iris Scale': 1.0, 'Iris Specularity': 0.68, 'Limbus Falloff': 3.757128, 'Limbus Scale': 2.087049, 'Normal UV Scale': 2.4, 'Pupil Scale': 0.8, 'RefractionDepthBias': 0.0, 'Sclera Brightness': 0.73, 'Sclera Env. Weight': 0.3, 'Sclera Rougness': 0.1, 'Sclera Shadow Hardness': 0.3, 'Sclera Shadow Radius': 0.5, 'Sclera Specularity': 0.3, 'Veins Weight': 1.2},
        'vec': {'Env. Rotation Axis': (0.0, 0.0, 1.0, 1.0), 'Eye Redness Color': (0.46875, 0.020902, 0.0, 1.0), 'Sclera Color': (0.614583, 0.531358, 0.531358, 1.0), 'Sclera Shadow Color': (0.23, 0.083042, 0.031906, 1.0)},
        'tex': {'Env. Map': ('TX_FX_EyeHighlights_SixPoint_ENV', '/Game/SirenBaseMaterials/DefaultTextures/TX_FX_EyeHighlights_SixPoint_ENV'), 'Iris Base Color Map': ('T_Chloe01_Eye', '/Game/Char/Chloe/Tex/Chloe01/T_Chloe01_Eye'), 'Normal Map': ('TX_DefaultEye_Wet_N', '/Game/SirenBaseMaterials/DefaultTextures/TX_DefaultEye_Wet_N'), 'Sclera Base Color Map': ('TX_DefaultEye_Sclera_BC', '/Game/SirenBaseMaterials/DefaultTextures/TX_DefaultEye_Sclera_BC')},
        'static': {'Use Secondary Environment': True, 'Enable Eye Redness': False}, 'shading': 'MSM_Eye', 'root': 'MM_Eye', 'twosided': False, 'blend': 'BLEND_Opaque', 'clip': 0.33329999446868896},
    'mi_david01_eye': {
        'scalar': {'AO Weight': 0.6, 'Eye Redness Hardness': 0.06, 'Eye Redness Radius ': 0.314, 'Flatten Normal': 0.95, 'Iris Brightness': 0.3, 'Iris Caustics': 0.276744, 'Iris Depth': 1.2, 'Iris Env. Weight': 0.3, 'Iris Radius': 0.16, 'Iris Roughness': 0.1, 'Iris Scale': 1.0, 'Iris Specularity': 0.3, 'Limbus Falloff': 3.757128, 'Limbus Scale': 2.087049, 'Normal UV Scale': 2.4, 'Pupil Scale': 0.75, 'RefractionDepthBias': 0.0, 'Sclera Brightness': 0.65, 'Sclera Env. Weight': 0.3, 'Sclera Rougness': 0.1, 'Sclera Shadow Hardness': 0.345133, 'Sclera Shadow Radius': 0.38, 'Sclera Specularity': 0.3, 'Veins Weight': 0.6},
        'vec': {'Env. Rotation Axis': (0.0, 0.0, 1.0, 1.0), 'Eye Redness Color': (0.46875, 0.020902, 0.0, 1.0), 'Sclera Color': (0.65625, 0.591309, 0.591309, 1.0), 'Sclera Shadow Color': (0.23, 0.083042, 0.031906, 1.0)},
        'tex': {'Env. Map': ('TX_FX_EyeHighlights_SixPoint_ENV', '/Game/SirenBaseMaterials/DefaultTextures/TX_FX_EyeHighlights_SixPoint_ENV'), 'Iris Base Color Map': ('T_David01_Eye', '/Game/Char/David/Tex/David01/T_David01_Eye'), 'Normal Map': ('TX_DefaultEye_Wet_N', '/Game/SirenBaseMaterials/DefaultTextures/TX_DefaultEye_Wet_N'), 'Sclera Base Color Map': ('TX_DefaultEye_Sclera_BC', '/Game/SirenBaseMaterials/DefaultTextures/TX_DefaultEye_Sclera_BC')},
        'static': {'Use Secondary Environment': True, 'Enable Eye Redness': False}, 'shading': 'MSM_Eye', 'root': 'MM_Eye', 'twosided': False, 'blend': 'BLEND_Opaque', 'clip': 0.33329999446868896},
    'mi_william01_eye': {
        'scalar': {'AO Weight': 0.6, 'Eye Redness Hardness': 0.06, 'Eye Redness Radius ': 0.314, 'Flatten Normal': 0.95, 'Iris Brightness': 1.0, 'Iris Caustics': 21.783548, 'Iris Depth': 1.2, 'Iris Env. Weight': 0.3, 'Iris Radius': 0.16, 'Iris Roughness': 0.1, 'Iris Scale': 1.0, 'Iris Specularity': 0.68, 'Limbus Falloff': 3.757128, 'Limbus Scale': 2.087049, 'Normal UV Scale': 2.4, 'Pupil Scale': 0.8, 'RefractionDepthBias': 0.0, 'Sclera Brightness': 0.6, 'Sclera Env. Weight': 0.3, 'Sclera Rougness': 0.1, 'Sclera Shadow Hardness': 0.345133, 'Sclera Shadow Radius': 0.38, 'Sclera Specularity': 0.3, 'Veins Weight': 0.6},
        'vec': {'Env. Rotation Axis': (0.0, 0.0, 1.0, 1.0), 'Eye Redness Color': (0.46875, 0.020902, 0.0, 1.0), 'Sclera Color': (0.614583, 0.531358, 0.531358, 1.0), 'Sclera Shadow Color': (0.23, 0.083042, 0.031906, 1.0)},
        'tex': {'Env. Map': ('TX_FX_EyeHighlights_SixPoint_ENV', '/Game/SirenBaseMaterials/DefaultTextures/TX_FX_EyeHighlights_SixPoint_ENV'), 'Iris Base Color Map': ('T_Max01_Eye', '/Game/Char/Max/Tex/Max01/T_Max01_Eye'), 'Normal Map': ('TX_DefaultEye_Wet_N', '/Game/SirenBaseMaterials/DefaultTextures/TX_DefaultEye_Wet_N'), 'Sclera Base Color Map': ('TX_DefaultEye_Sclera_BC', '/Game/SirenBaseMaterials/DefaultTextures/TX_DefaultEye_Sclera_BC')},
        'static': {'Use Secondary Environment': True, 'Enable Eye Redness': False}, 'shading': 'MSM_Eye', 'root': 'MM_Eye', 'twosided': False, 'blend': 'BLEND_Opaque', 'clip': 0.33329999446868896},
    'mi_warren01_eye': {
        'scalar': {'AO Weight': 0.6, 'Eye Redness Hardness': 0.06, 'Eye Redness Radius ': 0.314, 'Flatten Normal': 0.95, 'Iris Brightness': 0.3, 'Iris Caustics': 21.783548, 'Iris Depth': 1.2, 'Iris Env. Weight': 0.1, 'Iris Radius': 0.165, 'Iris Roughness': 0.1, 'Iris Scale': 1.0, 'Iris Specularity': 0.68, 'Limbus Falloff': 3.757128, 'Limbus Scale': 2.087049, 'Normal UV Scale': 2.4, 'Pupil Scale': 0.8, 'RefractionDepthBias': 0.0, 'Sclera Brightness': 0.5, 'Sclera Env. Weight': 0.1, 'Sclera Rougness': 0.1, 'Sclera Shadow Hardness': 0.5, 'Sclera Shadow Radius': 0.39, 'Sclera Specularity': 0.3, 'Veins Weight': 0.6},
        'vec': {'Env. Rotation Axis': (0.0, 0.0, 1.0, 1.0), 'Eye Redness Color': (0.46875, 0.020902, 0.0, 1.0), 'Sclera Color': (0.614583, 0.531358, 0.531358, 1.0), 'Sclera Shadow Color': (0.23, 0.083042, 0.031906, 1.0)},
        'tex': {'Env. Map': ('TX_FX_EyeHighlights_SixPoint_ENV', '/Game/SirenBaseMaterials/DefaultTextures/TX_FX_EyeHighlights_SixPoint_ENV'), 'Iris Base Color Map': ('T_David01_Eye', '/Game/Char/David/Tex/David01/T_David01_Eye'), 'Normal Map': ('TX_DefaultEye_Wet_N', '/Game/SirenBaseMaterials/DefaultTextures/TX_DefaultEye_Wet_N'), 'Sclera Base Color Map': ('TX_DefaultEye_Sclera_BC', '/Game/SirenBaseMaterials/DefaultTextures/TX_DefaultEye_Sclera_BC')},
        'static': {'Use Secondary Environment': True, 'Enable Eye Redness': False}, 'shading': 'MSM_Eye', 'root': 'MM_Eye', 'twosided': False, 'blend': 'BLEND_Opaque', 'clip': 0.33329999446868896},
    'mi_nathan01_eye': {
        'scalar': {'AO Weight': 0.6, 'Eye Redness Hardness': 0.06, 'Eye Redness Radius ': 0.314, 'Flatten Normal': 0.95, 'Iris Brightness': 1.0, 'Iris Caustics': 21.783548, 'Iris Depth': 1.2, 'Iris Env. Weight': 0.3, 'Iris Radius': 0.16, 'Iris Roughness': 0.1, 'Iris Scale': 1.0, 'Iris Specularity': 0.68, 'Limbus Falloff': 3.757128, 'Limbus Scale': 2.087049, 'Normal UV Scale': 2.4, 'Pupil Scale': 0.8, 'RefractionDepthBias': 0.0, 'Sclera Brightness': 0.6, 'Sclera Env. Weight': 0.3, 'Sclera Rougness': 0.1, 'Sclera Shadow Hardness': 0.345133, 'Sclera Shadow Radius': 0.38, 'Sclera Specularity': 0.3, 'Veins Weight': 0.6},
        'vec': {'Env. Rotation Axis': (0.0, 0.0, 1.0, 1.0), 'Eye Redness Color': (0.46875, 0.020902, 0.0, 1.0), 'Sclera Color': (0.614583, 0.531358, 0.531358, 1.0), 'Sclera Shadow Color': (0.23, 0.083042, 0.031906, 1.0)},
        'tex': {'Env. Map': ('TX_FX_EyeHighlights_SixPoint_ENV', '/Game/SirenBaseMaterials/DefaultTextures/TX_FX_EyeHighlights_SixPoint_ENV'), 'Iris Base Color Map': ('T_Chloe01_Eye', '/Game/Char/Chloe/Tex/Chloe01/T_Chloe01_Eye'), 'Normal Map': ('TX_DefaultEye_Wet_N', '/Game/SirenBaseMaterials/DefaultTextures/TX_DefaultEye_Wet_N'), 'Sclera Base Color Map': ('TX_DefaultEye_Sclera_BC', '/Game/SirenBaseMaterials/DefaultTextures/TX_DefaultEye_Sclera_BC')},
        'static': {'Use Secondary Environment': True, 'Enable Eye Redness': False}, 'shading': 'MSM_Eye', 'root': 'MM_Eye', 'twosided': False, 'blend': 'BLEND_Opaque', 'clip': 0.33329999446868896},
    'mi_victoria01_eye': {
        'scalar': {'AO Weight': 0.6, 'Eye Redness Hardness': 0.06, 'Eye Redness Radius ': 0.314, 'Flatten Normal': 0.95, 'Iris Brightness': 0.737292, 'Iris Caustics': 21.783548, 'Iris Depth': 1.2, 'Iris Env. Weight': 1.0, 'Iris Radius': 0.185, 'Iris Roughness': 0.1, 'Iris Scale': 1.0, 'Iris Specularity': 0.680952, 'Limbus Falloff': 3.757128, 'Limbus Scale': 2.087049, 'Normal UV Scale': 2.4, 'Pupil Scale': 1.0, 'RefractionDepthBias': 0.0, 'Sclera Brightness': 0.7, 'Sclera Env. Weight': 1.0, 'Sclera Rougness': 0.1, 'Sclera Shadow Hardness': 0.345133, 'Sclera Shadow Radius': 0.38, 'Sclera Specularity': 0.3, 'Veins Weight': 0.6},
        'vec': {'Env. Rotation Axis': (0.0, 0.0, 1.0, 1.0), 'Eye Redness Color': (0.46875, 0.020902, 0.0, 1.0), 'Sclera Color': (0.703125, 0.681151, 0.681151, 1.0), 'Sclera Shadow Color': (0.23, 0.083042, 0.031906, 1.0)},
        'tex': {'Env. Map': ('TX_FX_EyeHighlights_SixPoint_ENV', '/Game/SirenBaseMaterials/DefaultTextures/TX_FX_EyeHighlights_SixPoint_ENV'), 'Iris Base Color Map': ('T_Kate01_Eye', '/Game/Char/Kate/Tex/Kate01/T_Kate01_Eye'), 'Normal Map': ('TX_DefaultEye_Wet_N', '/Game/SirenBaseMaterials/DefaultTextures/TX_DefaultEye_Wet_N'), 'Sclera Base Color Map': ('TX_DefaultEye_Sclera_BC', '/Game/SirenBaseMaterials/DefaultTextures/TX_DefaultEye_Sclera_BC')},
        'static': {'Use Secondary Environment': True, 'Enable Eye Redness': False}, 'shading': 'MSM_Eye', 'root': 'MM_Eye', 'twosided': False, 'blend': 'BLEND_Opaque', 'clip': 0.33329999446868896},
    'mi_kate01_eye': {
        'scalar': {'AO Weight': 0.6, 'Eye Redness Hardness': 0.06, 'Eye Redness Radius ': 0.314, 'Flatten Normal': 0.95, 'Iris Brightness': 0.8, 'Iris Caustics': 21.783548, 'Iris Depth': 1.2, 'Iris Env. Weight': 0.1, 'Iris Radius': 0.185, 'Iris Roughness': 0.1, 'Iris Scale': 1.0, 'Iris Specularity': 0.680952, 'Limbus Falloff': 3.757128, 'Limbus Scale': 2.087049, 'Normal UV Scale': 2.4, 'Pupil Scale': 0.9, 'RefractionDepthBias': 0.0, 'Sclera Brightness': 0.77, 'Sclera Env. Weight': 0.1, 'Sclera Rougness': 0.1, 'Sclera Shadow Hardness': 0.345133, 'Sclera Shadow Radius': 0.38, 'Sclera Specularity': 0.3, 'Veins Weight': 0.6},
        'vec': {'Env. Rotation Axis': (0.0, 0.0, 1.0, 1.0), 'Eye Redness Color': (0.46875, 0.020902, 0.0, 1.0), 'Sclera Color': (0.583333, 0.565103, 0.565103, 1.0), 'Sclera Shadow Color': (0.23, 0.083042, 0.031906, 1.0)},
        'tex': {'Env. Map': ('TX_FX_EyeHighlights_SixPoint_ENV', '/Game/SirenBaseMaterials/DefaultTextures/TX_FX_EyeHighlights_SixPoint_ENV'), 'Iris Base Color Map': ('T_Kate01_Eye', '/Game/Char/Kate/Tex/Kate01/T_Kate01_Eye'), 'Normal Map': ('TX_DefaultEye_Wet_N', '/Game/SirenBaseMaterials/DefaultTextures/TX_DefaultEye_Wet_N'), 'Sclera Base Color Map': ('TX_DefaultEye_Sclera_BC', '/Game/SirenBaseMaterials/DefaultTextures/TX_DefaultEye_Sclera_BC')},
        'static': {'Use Secondary Environment': True, 'Enable Eye Redness': False}, 'shading': 'MSM_Eye', 'root': 'MM_Eye', 'twosided': False, 'blend': 'BLEND_Opaque', 'clip': 0.33329999446868896},
    'mi_dana01_eye': {'scalar': {'AO Weight': 0.6,
                'Eye Redness Hardness': 0.06,
                'Eye Redness Radius ': 0.314,
                'Flatten Normal': 0.95,
                'Iris Brightness': 0.4,
                'Iris Caustics': 21.783548,
                'Iris Depth': 1.2,
                'Iris Env. Weight': 0.1,
                'Iris Radius': 0.195,
                'Iris Roughness': 0.1,
                'Iris Scale': 0.92,
                'Iris Specularity': 0.68,
                'Limbus Falloff': 3.757128,
                'Limbus Scale': 2.087049,
                'Normal UV Scale': 2.4,
                'Pupil Scale': 0.7,
                'RefractionDepthBias': 0.0,
                'Sclera Brightness': 0.8,
                'Sclera Env. Weight': 0.1,
                'Sclera Rougness': 0.1,
                'Sclera Shadow Hardness': 0.345133,
                'Sclera Shadow Radius': 0.38,
                'Sclera Specularity': 0.3,
                'Veins Weight': 1.0},
     'vec': {'Env. Rotation Axis': (0.0, 0.0, 1.0, 1.0),
             'Eye Redness Color': (0.46875, 0.020902, 0.0, 1.0),
             'Sclera Color': (0.614583, 0.531358, 0.531358, 1.0),
             'Sclera Shadow Color': (0.23, 0.083042, 0.031906, 1.0)},
     'tex': {'Env. Map': ('TX_FX_EyeHighlights_SixPoint_ENV', '/Game/SirenBaseMaterials/DefaultTextures/TX_FX_EyeHighlights_SixPoint_ENV'),
             'Iris Base Color Map': ('T_Dana01_Eye', '/Game/Char/Dana/Tex/T_Dana01_Eye'),
             'Normal Map': ('TX_DefaultEye_Wet_N', '/Game/SirenBaseMaterials/DefaultTextures/TX_DefaultEye_Wet_N'),
             'Sclera Base Color Map': ('TX_DefaultEye_Sclera_BC', '/Game/SirenBaseMaterials/DefaultTextures/TX_DefaultEye_Sclera_BC')},
     'static': {'Use Secondary Environment': True, 'Enable Eye Redness': False},
     'shading': 'MSM_Eye',
     'root': 'MM_Eye',
     'twosided': False,
     'blend': 'BLEND_Opaque',
     'clip': 0.33329999446868896},
    'mi_frank01_eye': {'scalar': {'AO Weight': 0.6,
                'Eye Redness Hardness': 0.06,
                'Eye Redness Radius ': 0.314,
                'Flatten Normal': 0.95,
                'Iris Brightness': 0.15,
                'Iris Caustics': 0.276744,
                'Iris Depth': 1.2,
                'Iris Env. Weight': 0.1,
                'Iris Radius': 0.15,
                'Iris Roughness': 0.1,
                'Iris Scale': 1.0,
                'Iris Specularity': 0.3,
                'Limbus Falloff': 3.757128,
                'Limbus Scale': 2.087049,
                'Normal UV Scale': 2.4,
                'Pupil Scale': 0.73,
                'RefractionDepthBias': 0.0,
                'Sclera Brightness': 0.45,
                'Sclera Env. Weight': 0.1,
                'Sclera Rougness': 0.1,
                'Sclera Shadow Hardness': 0.345133,
                'Sclera Shadow Radius': 0.38,
                'Sclera Specularity': 0.3,
                'Veins Weight': 0.6},
     'vec': {'Env. Rotation Axis': (0.0, 0.0, 1.0, 1.0),
             'Eye Redness Color': (0.46875, 0.020902, 0.0, 1.0),
             'Sclera Color': (0.614583, 0.531358, 0.531358, 1.0),
             'Sclera Shadow Color': (0.23, 0.083042, 0.031906, 1.0)},
     'tex': {'Env. Map': ('TX_FX_EyeHighlights_SixPoint_ENV', '/Game/SirenBaseMaterials/DefaultTextures/TX_FX_EyeHighlights_SixPoint_ENV'),
             'Iris Base Color Map': ('T_David01_Eye', '/Game/Char/David/Tex/David01/T_David01_Eye'),
             'Normal Map': ('TX_DefaultEye_Wet_N', '/Game/SirenBaseMaterials/DefaultTextures/TX_DefaultEye_Wet_N'),
             'Sclera Base Color Map': ('TX_DefaultEye_Sclera_BC', '/Game/SirenBaseMaterials/DefaultTextures/TX_DefaultEye_Sclera_BC')},
     'static': {'Use Secondary Environment': True, 'Enable Eye Redness': False},
     'shading': 'MSM_Eye',
     'root': 'MM_Eye',
     'twosided': False,
     'blend': 'BLEND_Opaque',
     'clip': 0.33329999446868896},
    'mi_grant01_eye': {'scalar': {'AO Weight': 0.6,
                'Eye Redness Hardness': 0.06,
                'Eye Redness Radius ': 0.314,
                'Flatten Normal': 0.95,
                'Iris Brightness': 0.3,
                'Iris Caustics': 21.783548,
                'Iris Depth': 1.2,
                'Iris Env. Weight': 0.3,
                'Iris Radius': 0.16,
                'Iris Roughness': 0.1,
                'Iris Scale': 1.0,
                'Iris Specularity': 0.68,
                'Limbus Falloff': 3.757128,
                'Limbus Scale': 2.087049,
                'Normal UV Scale': 2.4,
                'Pupil Scale': 0.8,
                'RefractionDepthBias': 0.0,
                'Sclera Brightness': 0.9,
                'Sclera Env. Weight': 0.3,
                'Sclera Rougness': 0.1,
                'Sclera Shadow Hardness': 0.345133,
                'Sclera Shadow Radius': 0.38,
                'Sclera Specularity': 0.3,
                'Veins Weight': 1.2},
     'vec': {'Env. Rotation Axis': (0.0, 0.0, 1.0, 1.0),
             'Eye Redness Color': (0.46875, 0.020902, 0.0, 1.0),
             'Sclera Color': (0.614583, 0.531358, 0.531358, 1.0),
             'Sclera Shadow Color': (0.23, 0.083042, 0.031906, 1.0)},
     'tex': {'Env. Map': ('TX_FX_EyeHighlights_SixPoint_ENV', '/Game/SirenBaseMaterials/DefaultTextures/TX_FX_EyeHighlights_SixPoint_ENV'),
             'Iris Base Color Map': ('T_David01_Eye', '/Game/Char/David/Tex/David01/T_David01_Eye'),
             'Normal Map': ('TX_DefaultEye_Wet_N', '/Game/SirenBaseMaterials/DefaultTextures/TX_DefaultEye_Wet_N'),
             'Sclera Base Color Map': ('TX_DefaultEye_Sclera_BC', '/Game/SirenBaseMaterials/DefaultTextures/TX_DefaultEye_Sclera_BC')},
     'static': {'Use Secondary Environment': True, 'Enable Eye Redness': False},
     'shading': 'MSM_Eye',
     'root': 'MM_Eye',
     'twosided': False,
     'blend': 'BLEND_Opaque',
     'clip': 0.33329999446868896}
}

def _slot_materials(ctx, pkg, slots, opt):
    """Resolve every slot to (cache key, material name, package ref) with the engine-quirk substitutions."""
    out = []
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
        if res and "eyeshadow" in s["slot"].lower().replace("_", "") and "shadow" not in name.lower():
            # Some meshes (CH_S_KateSuit01) list the eye-shadow slot with the *teeth* instance; the slot name says
            # what it is. Prefer the character's own MI_*_EyeShadow, else the shared MM_EyeShadow.
            alt = [("/Game/SirenBaseMaterials/Character/MM_EyeShadow", "MM_EyeShadow")]
            head = res["package"].rpartition("/")[0] if res.get("package") else ""
            alt.insert(0, (head + "/" + s["slot"], s["slot"]))
            for pk, nm in alt:
                if ctx.find_package_file(pk):
                    ctx.substituted.add("%s slot: %s -> %s" % (s["slot"], name, nm))
                    res, name = {"package": pk, "name": nm}, nm
                    break
            else:
                name = "MM_EyeShadow"
                res = {"package": "/Game/SirenBaseMaterials/Character/MM_EyeShadow", "name": "MM_EyeShadow"}
        out.append(((res["package"] if res else None, name), name, res))
    return out


def prefetch_textures(ctx, params_list):
    """Decode the .uasset textures the given materials use in a thread pool (numpy releases the GIL), so the node building
    that follows finds them ready. Textures that exist as image files, are already loaded, or are missing are skipped."""
    todo = {}
    for params in params_list:
        for tname, tpkg in ((v[0], v[1]) for v in (params or {}).get("tex", {}).values() if v):
            if tname in todo or tname in ctx.prefetched or bpy.data.images.get(tname) is not None:
                continue
            f = ctx.find_package_file(tpkg) if tpkg else None
            if not f or ctx.find_image(tname, tpkg):
                continue
            todo[tname] = f
    if len(todo) < 2:
        return
    from concurrent.futures import ThreadPoolExecutor
    want_raw = bool(ctx.export_dir)

    def work(item):
        tname, f = item
        try:
            pk = Package(f)
            return tname, f, pk, decode_texture_package(pk, f, with_raw=want_raw)
        except Exception:
            return tname, f, None, None

    with ThreadPoolExecutor(max_workers=min(8, os.cpu_count() or 4, len(todo))) as ex:
        for tname, f, pk, res in ex.map(work, list(todo.items())):
            if pk is not None:
                ctx.pkg_cache.setdefault(f, pk)
            if res is not None:
                ctx.prefetched[tname] = res


def materials_for_slots(ctx, pkg, slots, opt=None):
    items = _slot_materials(ctx, pkg, slots, opt)
    params_by_key = {}
    for key, name, res in items:                     # pass 1: parameters (cheap)
        if key in ctx.mat_cache or key in params_by_key:
            continue
        params = None
        if res and res["package"]:
            try:
                params = ctx.material_params(res["package"], res["name"])
            except Exception as e:
                print("[uasset] material %s: %s" % (name, e))
        if params is None and name.lower() in EYE_PRESETS:
            import copy
            params = copy.deepcopy(EYE_PRESETS[name.lower()])
            ctx.substituted.add("%s: file not found, built-in eye preset used" % name)
        if params is None:
            ctx.missing_materials.add(name)
        params_by_key[key] = params
    if getattr(opt, "parallel_textures", True):
        try:
            ctx._find_by_name("")                    # build the file indexes before the worker threads read them
            ctx.find_image("", "")
            prefetch_textures(ctx, params_by_key.values())
        except Exception as e:
            print("[uasset] texture prefetch failed (decoding on demand): %s" % e)
    result = []
    for key, name, res in items:                     # pass 2: build the node trees
        if key not in ctx.mat_cache:
            ctx.mat_cache[key] = build_material(ctx, name, params_by_key.get(key))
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
    """Vertex groups from per-vertex (bone, weight) influences. Influences of the same bone on a vertex are summed; all
    vertices of one bone that share a weight are added with a single call."""
    N, k = bones.shape
    w = weights.astype(np.int64).ravel()
    vi = np.repeat(np.arange(N, dtype=np.int64), k)
    bi = bones.astype(np.int64).ravel()
    m = w > 0
    if not m.any():
        return
    key = bi[m] * N + vi[m]
    uk, inv = np.unique(key, return_inverse=True)
    tot = np.minimum(np.bincount(inv, weights=w[m]).astype(np.int64), 255)
    ub, uv = uk // N, uk % N
    order = np.lexsort((tot, ub))                     # by bone, then weight
    ub, uv, tot = ub[order], uv[order], tot[order]
    cut = np.nonzero((np.diff(ub) != 0) | (np.diff(tot) != 0))[0] + 1
    starts = np.concatenate(([0], cut))
    ends = np.concatenate((cut, [len(ub)]))
    groups = {}
    for s_, e_ in zip(starts.tolist(), ends.tolist()):
        b_ = int(ub[s_])
        vg = groups.get(b_)
        if vg is None:
            vg = groups[b_] = obj.vertex_groups.new(name=_bname(bone_names[b_]))
        vg.add(uv[s_:e_].tolist(), float(tot[s_]) / 255.0, 'REPLACE')


def _hair_occlusion(verts, faces, tri_mat, mats):
    """Per-vertex hair occlusion (0 = open, 1 = most occluded) for the hair slots: geometric ambient occlusion of every hair
    vertex against the whole character mesh (scalp, hat, other cards), a stand-in for the engine's screen-space occlusion that
    darkens the roots, parting and inner layers in game. The hair material multiplies colour and specular by it.
    Returns a float32 array (one value per vertex) or None."""
    try:
        from mathutils.bvhtree import BVHTree
        from mathutils import Vector
        hair_slots = [i for i, m in enumerate(mats) if m is not None and m.get("ue_hair")]
        sel = np.isin(np.clip(tri_mat, 0, len(mats) - 1), hair_slots)
        vi = np.unique(faces[sel].ravel())
        if len(vi) < 8:
            return None
        tree = BVHTree.FromPolygons([tuple(v) for v in verts.tolist()], [tuple(f) for f in faces.tolist()], epsilon=1e-6)
        n_dir, radius, eps = 20, 0.045, 0.0015                   # metres (the importer scales to Blender units)
        k = np.arange(n_dir) + 0.5                               # Fibonacci sphere
        z = 1 - 2 * k / n_dir
        phi = k * np.pi * (3 - np.sqrt(5))
        dirs = [Vector((float(np.sqrt(1 - zz * zz) * np.cos(ph)), float(np.sqrt(1 - zz * zz) * np.sin(ph)), float(zz)))
                for zz, ph in zip(z, phi)]
        occ = np.zeros(len(verts), np.float32)
        for i in vi:
            o = Vector(verts[i].tolist())
            hit = 0
            for d in dirs:
                r = tree.ray_cast(o + d * eps, d, radius)
                if r[0] is not None:
                    hit += 1
            occ[i] = hit / n_dir
        lo, hi = np.percentile(occ[vi], 5), np.percentile(occ[vi], 95)
        occ[vi] = np.clip((occ[vi] - lo) / max(hi - lo, 1e-6), 0.0, 1.0)
        return occ
    except Exception as e:
        print("[uasset] hair occlusion attribute failed:", e)
        return None


def parse_morph_targets(pkg, mesh_exp):
    """MorphTarget exports of a SkeletalMesh package -> [(name, vertex indices (n,), position deltas (n,3) in UE cm)].
    Layout after the tagged properties (BaseSkelMesh): int32 object-guid flag, FStripDataFlags (2 bytes), int32 LOD count,
    then per LOD model: int32 delta count, deltas of 28 bytes (FVector PositionDelta, FVector TangentZDelta, uint32
    SourceIdx = vertex index in the LOD's render vertex buffer), int32 NumVertices, int32[] SectionIndices, bool."""
    out = []
    me_idx = pkg.exports.index(mesh_exp) + 1
    dt = np.dtype([('p', '<f4', 3), ('t', '<f4', 3), ('i', '<u4')])
    for e in pkg.exports:
        if pkg.class_name(e) != "MorphTarget":
            continue
        try:
            blob = pkg.export_blob(e)
            r = Reader(blob)
            props = read_tagged(pkg, r, len(blob))
            base = props.get("BaseSkelMesh")
            if isinstance(base, int) and base != me_idx:
                continue
            p = r.p + 4 + 2
            nlod = struct.unpack_from('<i', blob, p)[0]
            n = struct.unpack_from('<i', blob, p + 4)[0]
            if nlod < 1 or n < 0 or p + 8 + n * 28 > len(blob):
                continue
            d = np.frombuffer(blob, dt, n, p + 8)
            out.append((e["name"], d['i'].astype(np.int64), np.array(d['p'], np.float32)))
        except Exception as ex:
            print("[uasset] morph target %s: %s" % (e["name"], ex))
    return out


def add_morph_shape_keys(obj, vmap, N, morphs, scale):
    """One relative shape key per morph target that touches the object's vertices (Basis first)."""
    me = obj.data
    nv = len(me.vertices)
    if not morphs or nv == 0:
        return 0
    vid = np.arange(N) if vmap is None else np.asarray(vmap)
    if len(vid) != nv:
        return 0
    basis = np.empty(nv * 3, np.float32)
    me.vertices.foreach_get("co", basis)
    basis = basis.reshape(-1, 3)
    mir = np.array([1.0, -1.0, 1.0], np.float32) * np.float32(scale)
    made = 0
    for name, idx, dp in morphs:
        ok = idx < N
        dense = np.zeros((N, 3), np.float32)
        dense[idx[ok]] = dp[ok]
        d = dense[vid]
        if not d.any():
            continue
        if made == 0:
            obj.shape_key_add(name="Basis", from_mix=False)
        sk = obj.shape_key_add(name=name, from_mix=False)
        sk.data.foreach_set("co", (basis + d * mir).ravel())
        sk.value = 0.0
        sk.slider_min, sk.slider_max = 0.0, 1.0
        made += 1
    return made


def _wrap_hair_uvs(uvs, faces, tri_mat, mats):
    """The game tiles hair textures: card UVs lie far outside 0-1 (several tiles in U, negative values). Every connected card
    (vertices joined through the hair triangles) is moved by whole texture tiles so its centre lies in the 0-1 tile.
    Whole-tile shifts do not change how a repeating texture looks, but UV editors / other DCC tools show the hair inside 0-1.
    Returns a new (N,2) array (or the input when there is nothing to do)."""
    hair_slots = [i for i, m in enumerate(mats) if m is not None and m.get("ue_hair")]
    if not hair_slots or uvs is None:
        return uvs
    sel = np.isin(np.clip(tri_mat, 0, len(mats) - 1), hair_slots)
    if not sel.any():
        return uvs
    f = faces[sel]
    vi = np.unique(f.ravel())
    lab = np.arange(len(uvs), dtype=np.int64)
    ea = np.concatenate([f[:, 0], f[:, 1], f[:, 2]])
    eb = np.concatenate([f[:, 1], f[:, 2], f[:, 0]])
    for _ in range(100000):                      # min-label propagation = connected components
        m = np.minimum(lab[ea], lab[eb])
        new = lab.copy()
        np.minimum.at(new, ea, m)
        np.minimum.at(new, eb, m)
        new = new[new]                           # pointer jumping speeds up long strips
        if np.array_equal(new, lab):
            break
        lab = new
    out = uvs.astype(np.float32).copy()
    l = lab[vi]
    order = np.argsort(l, kind="stable")
    vs, ls = vi[order], l[order]
    cut = np.concatenate(([0], np.nonzero(np.diff(ls))[0] + 1, [len(ls)]))
    for a, b in zip(cut[:-1], cut[1:]):
        idx = vs[a:b]
        c = out[idx]
        out[idx] -= np.floor((c.min(axis=0) + c.max(axis=0)) * 0.5).astype(np.float32)   # tile that holds the card's centre
    return out


def build_object(name, md, scale, use_normals, bl_materials, face_mask=None):
    """Create one mesh object. face_mask (bool per triangle of md["faces"]) builds only those triangles (split import);
    returns (object, vmap) where vmap lists the md vertex index of every new vertex (None = all, in order)."""
    # UE: left-handed, Z-up, cm  ->  Blender: right-handed, Z-up, m (mirror Y)
    verts_all = md["pos"] * np.array([1, -1, 1], dtype=np.float32) * scale
    faces_all = md["faces"]      # mirroring Y already flips handedness: keep UE winding (verified vs normals)
    keep0 = (faces_all[:, 0] != faces_all[:, 1]) & (faces_all[:, 1] != faces_all[:, 2]) & (faces_all[:, 0] != faces_all[:, 2])
    faces, tri_mat = faces_all[keep0], md["tri_mat"][keep0]

    occ = None
    if bl_materials and any(m is not None and m.get("ue_hair") for m in bl_materials):
        if "_occ" not in md:                    # computed once against the whole mesh, shared by the split parts
            md["_occ"] = _hair_occlusion(verts_all, faces, tri_mat, bl_materials)
        occ = md["_occ"]

    vmap = None
    verts = verts_all
    if face_mask is not None:
        sel = face_mask[keep0]
        faces, tri_mat = faces[sel], tri_mat[sel]
        vmap, inv = np.unique(faces.ravel(), return_inverse=True)
        faces = inv.reshape(-1, 3)
        verts = verts_all[vmap]

    mesh = bpy.data.meshes.new(name)
    mesh.from_pydata(verts.tolist(), [], faces.tolist())
    mesh.update()

    if bl_materials:
        if face_mask is None:
            for m in bl_materials:
                mesh.materials.append(m)
            mi = np.clip(tri_mat, 0, len(bl_materials) - 1).astype(np.int32)
        else:                                   # only the materials this part uses
            tm = np.clip(tri_mat, 0, len(bl_materials) - 1)
            used = np.unique(tm)
            for u in used:
                mesh.materials.append(bl_materials[int(u)])
            mi = np.searchsorted(used, tm).astype(np.int32)
        mesh.polygons.foreach_set("material_index", mi)

    if occ is not None:
        attr = mesh.attributes.new("ue_hair_occ", 'FLOAT', 'POINT')
        attr.data.foreach_set("value", occ if vmap is None else occ[vmap])

    vid = mesh.attributes.new("ue_vid", 'INT', 'POINT')           # source vertex index (used by the exporter)
    vid.data.foreach_set("value", (np.arange(len(verts_all)) if vmap is None else vmap).astype(np.int32))
    mesh["ue_vcount"] = int(len(verts_all))

    if md.get("_wrap_uv") and md["uvs"] is not None and bl_materials:
        if "_uv_wrapped" not in md:             # computed once against the whole mesh, shared by the split parts
            md["_uv_wrapped"] = _wrap_hair_uvs(md["uvs"], faces, tri_mat, bl_materials)
        src_uv = md["_uv_wrapped"]
    else:
        src_uv = md["uvs"]
    uvs = src_uv if (src_uv is None or vmap is None) else src_uv[vmap]
    if uvs is not None:
        layer = mesh.uv_layers.new(name="UVMap")
        loop_v = np.empty(len(mesh.loops), dtype=np.int64)
        mesh.loops.foreach_get("vertex_index", loop_v)
        luv = uvs[loop_v].copy()
        luv[:, 1] = 1.0 - luv[:, 1]
        layer.data.foreach_set("uv", luv.ravel())

    if use_normals and md["normals"] is not None:
        try:
            n = md["normals"] if vmap is None else md["normals"][vmap]
            n = n * np.array([1, -1, 1], dtype=np.float32)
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
    return obj, vmap


def split_groups(md, bl_mats, mode):
    """Face masks for the split import. mode 'MATERIAL': one group per distinct material (slots that share a material are
    merged); 'SECTION': one group per render section (the engine's triangle sets / draw calls).
    Returns [(label, mask)], or [] when there is only one group (nothing to split)."""
    faces = md["faces"]
    nt = len(faces)
    tm = md["tri_mat"]
    groups = []
    if mode == "SECTION" and md.get("sections"):
        for k, s in enumerate(md["sections"]):
            a = s["first"] // 3
            mask = np.zeros(nt, bool)
            mask[a:a + s["tris"]] = True
            mat = ""
            if bl_mats and 0 <= s["mat"] < len(bl_mats) and bl_mats[s["mat"]] is not None:
                mat = bl_mats[s["mat"]].name
            elif md["slots"] and 0 <= s["mat"] < len(md["slots"]):
                mat = md["slots"][s["mat"]].get("slot", "")
            groups.append(("Sec%02d%s" % (k, "_" + mat if mat else ""), mask))
    else:
        slot_key = {}
        for i in np.unique(tm):
            i = int(i)
            m = bl_mats[i] if bl_mats and 0 <= i < len(bl_mats) else None
            if m is not None:
                key, label = ("mat", m.name), m.name
            else:
                sn = md["slots"][i].get("slot", "") if md["slots"] and 0 <= i < len(md["slots"]) else ""
                key, label = ("slot", i), sn or ("Mat%d" % i)
            slot_key.setdefault(key, [label, []])[1].append(i)
        for key, (label, slots) in slot_key.items():
            groups.append((label, np.isin(tm, slots)))
    return groups if len(groups) > 1 else []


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


def import_mesh_export(ctx, pkg, exp, cls, opt, report, allow_split=True):
    """Import one StaticMesh / SkeletalMesh export. Returns the list of created objects ([] on failure);
    the first object without a parent is the one to place. With opt.split_mode MATERIAL / SECTION the mesh becomes one
    object per material / render section, all under the armature (skeletal) or an empty named like the mesh (static)."""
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

    if not getattr(opt, "hair_occlusion", True):
        md["_occ"] = None
    md["_wrap_uv"] = bool(getattr(opt, "wrap_hair_uvs", True))
    mode = getattr(opt, "split_mode", "NONE") if allow_split else "NONE"
    groups = split_groups(md, bl_mats, mode) if mode != "NONE" else []
    if mode != "NONE" and not groups:
        report({'INFO'}, "%s: only one %s, not split" % (exp["name"], "material" if mode == "MATERIAL" else "section"))
    parts = []                                    # [(object, vmap)]
    if groups:
        for label, mask in groups:
            parts.append(build_object("%s_%s" % (exp["name"], label), md, opt.scale, opt.use_normals, bl_mats, mask))
    else:
        parts.append(build_object(exp["name"], md, opt.scale, opt.use_normals, bl_mats))
    for o, _ in parts:
        o["ue_source"] = pkg.path
        o["ue_export"] = exp["name"]
        o["ue_class"] = cls
    if skeletal and getattr(opt, "import_morphs", True):
        try:
            morphs = parse_morph_targets(pkg, exp)
            if morphs:
                counts = [add_morph_shape_keys(o, vm, md["offs"]["N"], morphs, opt.scale) for o, vm in parts]
                report({'INFO'}, "%s: %d morph target(s) imported as shape keys" % (exp["name"], max(counts)))
        except Exception as ex:
            report({'WARNING'}, "%s: morph targets failed: %s" % (exp["name"], ex))
    created = [o for o, _ in parts]

    arm = None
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
            if md["bones"] is None:
                report({'WARNING'}, "%s: skin weights not found (armature only)" % exp["name"])
            # bone indices refer to the MESH skeleton; vertex groups are named by bone
            m2r = rig.get("mesh_to_rig")
            wn = [rig["names"][j] for j in m2r] if m2r else skel["names"]
            for obj, vmap in parts:
                if md["bones"] is not None:
                    if vmap is None:
                        apply_weights(obj, wn, md["bones"], md["weights"])
                    else:
                        apply_weights(obj, wn, md["bones"][vmap], md["weights"][vmap])
                obj.parent = arm
                mod = obj.modifiers.new("Armature", 'ARMATURE')
                mod.object = arm
    if groups and arm is None:                    # several pieces and no armature: group them under an empty
        root = bpy.data.objects.new(exp["name"], None)
        bpy.context.collection.objects.link(root)
        for obj, _ in parts:
            obj.parent = root
        created.insert(0, root)
    return created


# ==========================================================================
# Physics assets (PhysicsAsset: collision bodies per bone + constraints)
# ==========================================================================
def _ue_frame(pos, pri, sec):
    """FConstraintInstance reference frame as a 4x4 (UE space): X = PriAxis, Z = SecAxis, Y = Sec x Pri."""
    pos = np.array(pos if pos is not None else (0, 0, 0), float)
    pri = np.array(pri if pri is not None else (1, 0, 0), float)
    sec = np.array(sec if sec is not None else (0, 0, 1), float)
    pri = pri / (np.linalg.norm(pri) or 1.0)
    sec = sec / (np.linalg.norm(sec) or 1.0)
    y = np.cross(sec, pri)
    y = y / (np.linalg.norm(y) or 1.0)
    M = np.eye(4)
    M[:3, 0], M[:3, 1], M[:3, 2], M[:3, 3] = pri, y, sec, pos
    return M


def _ue_elem_matrix(el):
    """Shape-to-bone transform (UE space, cm) of a collision element: translate(Center) * rotate(Rotation)."""
    M = np.eye(4)
    rot = el.get("Rotation")
    if isinstance(rot, tuple) and len(rot) == 3:
        M[:3, :3] = ue_rotator_matrix(*rot)
    c = el.get("Center")
    if isinstance(c, tuple) and len(c) == 3:
        M[:3, 3] = c
    return M


def parse_physics_asset(pkg):
    """-> {"name", "bodies": [{"bone", "shapes": [shape]}], "constraints": [{...}]} (UE space, cm) or None.
    shape = {"type": box|sphere|sphyl|convex, "matrix": 4x4, ...dimensions}. Only boxes occur in Life is Strange's
    character assets, spheres/capsules/convex hulls follow the engine's FKAggregateGeom layout."""
    pa = next((e for e in pkg.exports if pkg.class_name(e) == "PhysicsAsset"), None)
    if pa is None:
        return None
    out = {"name": pa["name"], "bodies": [], "constraints": [], "path": pkg.path}
    for exp in pkg.exports:
        cls = pkg.class_name(exp)
        if cls not in ("SkeletalBodySetup", "PhysicsConstraintTemplate"):
            continue
        r = Reader(pkg.data, exp["offset"])
        props = read_tagged(pkg, r, exp["offset"] + exp["size"])
        if cls == "SkeletalBodySetup":
            geom = props.get("AggGeom") or {}
            shapes = []
            for _i, el in enumerate(geom.get("BoxElems") or []):
                shapes.append({"type": "box", "matrix": _ue_elem_matrix(el), "idx": _i,
                               "size": (float(el.get("X", 0.0)), float(el.get("Y", 0.0)), float(el.get("Z", 0.0)))})
            for _i, el in enumerate(geom.get("SphereElems") or []):
                shapes.append({"type": "sphere", "matrix": _ue_elem_matrix(el), "idx": _i, "radius": float(el.get("Radius", 0.0))})
            for _i, el in enumerate(geom.get("SphylElems") or geom.get("CapsuleElems") or []):
                shapes.append({"type": "sphyl", "matrix": _ue_elem_matrix(el), "idx": _i,
                               "radius": float(el.get("Radius", 0.0)), "length": float(el.get("Length", 0.0))})
            for el in geom.get("ConvexElems") or []:
                vd, idx = el.get("VertexData"), el.get("IndexData")
                if not vd or not idx:
                    continue                     # cooked collision keeps only the baked hull: nothing to show
                shapes.append({"type": "convex", "matrix": np.eye(4), "verts": np.array(vd, float),
                               "indices": np.array(idx, int).reshape(-1, 3)})
            out["bodies"].append({"bone": str(props.get("BoneName", exp["name"])), "shapes": shapes,
                                  "no_collision": "Disabled" in str(props.get("CollisionReponse", "")),
                                  "name": exp["name"]})
        else:
            di = props.get("DefaultInstance") or {}
            b1, b2 = di.get("ConstraintBone1"), di.get("ConstraintBone2")
            if not b1 or not b2:
                continue
            out["constraints"].append({
                "export": exp["name"], "name": str(di.get("JointName") or exp["name"]), "bone1": str(b1), "bone2": str(b2),
                "frame1": _ue_frame(di.get("Pos1"), di.get("PriAxis1"), di.get("SecAxis1")),
                "frame2": _ue_frame(di.get("Pos2"), di.get("PriAxis2"), di.get("SecAxis2"))})
    return out


def physics_rig(pa):
    """Skeleton implied by the constraints: bone2 is the parent of bone1 and Pos2 is the child joint's position in the
    parent's space (the child bone's rest rotation relative to its parent is identity in these rigs, the constraint
    frames only encode twist-axis choices). Root bones (never a child) get the engine's usual 'Reference' orientation
    (Maya Y-up -> Z-up) when the joints spread vertically along Y instead of Z. Returns a skeleton dict for build_armature
    plus the bones' UE-space world matrices."""
    names, parents, loc = [], [], []
    idx = {}

    def add(n, par, p):
        idx[n.lower()] = len(names)
        names.append(n)
        parents.append(par)
        loc.append(p)

    children = {c["bone1"].lower() for c in pa["constraints"]}
    for c in pa["constraints"]:
        if c["bone2"].lower() not in children and c["bone2"].lower() not in idx:
            add(c["bone2"], -1, (0.0, 0.0, 0.0))
    pending, progress = list(pa["constraints"]), True
    while pending and progress:
        progress, rest = False, []
        for c in pending:
            p = idx.get(c["bone2"].lower())
            if c["bone1"].lower() in idx:
                progress = True
            elif p is None:
                rest.append(c)
            else:
                add(c["bone1"], p, tuple(c["frame2"][:3, 3]))
                progress = True
        pending = rest
    # bodies on bones that no constraint mentions hang off the first root
    for b in pa["bodies"]:
        if b["bone"].lower() not in idx:
            add(b["bone"], 0 if names else -1, (0.0, 0.0, 0.0))
    n = len(names)
    G = [None] * n
    for i in range(n):
        L = np.eye(4)
        L[:3, 3] = loc[i]
        G[i] = G[parents[i]] @ L if parents[i] >= 0 else L
    pts = np.array([g[:3, 3] for g in G]) if n else np.zeros((1, 3))
    quat = np.zeros((n, 4), np.float32)
    quat[:, 3] = 1.0
    if n and (np.ptp(pts[:, 1]) > np.ptp(pts[:, 2])):     # lying along Y: stand it up like the engine's root bone does
        s = math.sqrt(0.5)
        for i in range(n):
            if parents[i] < 0:
                quat[i] = (-s, 0.0, 0.0, s)
    return {"names": names, "parents": parents, "quat": quat,
            "loc": np.array(loc, np.float32).reshape(-1, 3), "scale": np.ones((n, 3), np.float32)}


def _outward(v, f):
    """Reverse the face winding when the signed volume is negative (so normals point out of the shape)."""
    v = np.asarray(v, float)
    vol = 0.0
    for t in f:
        for k in range(1, len(t) - 1):
            vol += np.dot(v[t[0]], np.cross(v[t[k]], v[t[k + 1]]))
    return (v, [tuple(t[::-1]) for t in f]) if vol < 0 else (v, [tuple(t) for t in f])


def _shape_mesh(sh, scale):
    """Vertices (Blender units, shape-local, Y mirrored) and faces of a collision shape."""
    v, f = _shape_mesh_raw(sh, scale)
    return _outward(v, f)


def _shape_mesh_raw(sh, scale):
    mir = np.array([1.0, -1.0, 1.0])
    if sh["type"] == "box":
        h = np.array(sh["size"]) * 0.5
        v = np.array([[x, y, z] for x in (-1, 1) for y in (-1, 1) for z in (-1, 1)], float) * h
        f = [(0, 1, 3, 2), (4, 6, 7, 5), (0, 4, 5, 1), (2, 3, 7, 6), (0, 2, 6, 4), (1, 5, 7, 3)]
        return v * mir * scale, f
    if sh["type"] in ("sphere", "sphyl"):
        # a profile revolved around local Z: top pole -> top hemisphere -> cylinder -> bottom hemisphere -> bottom pole
        r = sh["radius"]
        half = sh.get("length", 0.0) * 0.5
        rings, seg = 8, 16
        prof = [(r * math.sin(math.pi * 0.5 * k / rings), half + r * math.cos(math.pi * 0.5 * k / rings))
                for k in range(rings + 1)]
        bottom = [(rr, -z) for rr, z in reversed(prof)]
        if half <= 1e-9:
            bottom = bottom[1:]                           # sphere: the two equators coincide
        prof += bottom
        prof[0] = (0.0, prof[0][1])
        prof[-1] = (0.0, prof[-1][1])
        v, f = [(0.0, 0.0, prof[0][1])], []
        rows = []
        for rr, z in prof[1:-1]:
            rows.append(len(v))
            v += [(rr * math.cos(2 * math.pi * j / seg), rr * math.sin(2 * math.pi * j / seg), z) for j in range(seg)]
        v.append((0.0, 0.0, prof[-1][1]))
        last = len(v) - 1
        for j in range(seg):
            f.append((0, rows[0] + (j + 1) % seg, rows[0] + j))
        for a, b in zip(rows[:-1], rows[1:]):
            for j in range(seg):
                f.append((a + j, a + (j + 1) % seg, b + (j + 1) % seg, b + j))
        for j in range(seg):
            f.append((last, rows[-1] + j, rows[-1] + (j + 1) % seg))
        v = np.array(v) * mir * scale
        return v, f
    v = np.array(sh["verts"]) * mir * scale
    return v, [tuple(t) for t in sh["indices"].tolist()]


def _bl_matrix_from_ue(M, scale):
    return Matrix(ue_to_blender_matrix(np.asarray(M, float), scale).tolist())


def _find_rig_armature(context, bone_names):
    """Armature in the scene whose bones best match the physics bones (active first, then selected, then any)."""
    want = {b.lower() for b in bone_names}
    cands, seen = [], set()
    for o in [context.view_layer.objects.active] + list(context.selected_objects) + list(context.scene.objects):
        if o is not None and o.type == 'ARMATURE' and o.name not in seen:
            seen.add(o.name)
            cands.append(o)
    best, best_frac = None, 0.0
    for o in cands:
        have = {b.name.lower() for b in o.data.bones}
        frac = len(want & have) / max(1, len(want))
        if frac > best_frac + 1e-9:
            best, best_frac = o, frac
    return (best, best_frac) if best_frac >= 0.6 else (None, best_frac)


def _parent_to_bone(obj, arm, bone, world):
    """Bone-parent obj so that it sits at 'world' now and follows the bone afterwards. Blender measures bone children from
    the bone's tail, so the parent matrix is read back instead of assumed."""
    obj.parent = arm
    obj.parent_type = 'BONE'
    obj.parent_bone = bone
    obj.matrix_parent_inverse = Matrix.Identity(4)
    obj.matrix_basis = Matrix.Identity(4)
    bpy.context.view_layer.update()
    obj.matrix_parent_inverse = obj.matrix_world.inverted()
    obj.matrix_basis = world


def build_physics(ctx_name, pa, opt, report):
    """Create the bodies (wire-frame boxes / spheres / capsules / hulls) and constraints (empties) of a physics asset as
    children of the matching bones. Returns the number of objects created."""
    context = bpy.context
    scale = opt.scale
    bones = [b["bone"] for b in pa["bodies"]] + [c["bone1"] for c in pa["constraints"]] + \
            [c["bone2"] for c in pa["constraints"]]
    arm, frac = (None, 0.0)
    if getattr(opt, "physics_skeleton", "AUTO") == "AUTO":
        arm, frac = _find_rig_armature(context, bones)
    built = False
    if arm is None:
        rig = physics_rig(pa)
        arm = build_armature(pa["name"] + "_Skeleton", rig, scale)
        arm["ue_note"] = "Skeleton rebuilt from the physics constraints (joint positions only)"
        built = True
        report({'INFO'}, "%s: no armature with matching bones found (best match %d%%): rebuilt a skeleton from the "
                         "constraints" % (pa["name"], int(frac * 100)))
    else:
        report({'INFO'}, "%s: using armature '%s' (%d%% of the bones match)" % (pa["name"], arm.name, int(frac * 100)))
    bmap = {b.name.lower(): b.name for b in arm.data.bones}

    # an existing armature may use another scale: derive it from the constraint offsets
    if not built:
        ratios = []
        for c in pa["constraints"]:
            b1, b2 = bmap.get(c["bone1"].lower()), bmap.get(c["bone2"].lower())
            d = float(np.linalg.norm(c["frame2"][:3, 3]))
            if b1 and b2 and d > 1.0:
                ratios.append((arm.data.bones[b1].matrix_local.translation -
                               arm.data.bones[b2].matrix_local.translation).length / d)
        if ratios:
            est = float(np.median(ratios))
            if not 0.67 < est / scale < 1.5:
                report({'INFO'}, "%s: armature scale %.5g differs from the Scale option, using it for the shapes"
                       % (pa["name"], est))
                scale = est

    coll = bpy.data.collections.new(pa["name"])
    context.scene.collection.children.link(coll)
    made = 0
    missing = set()
    if opt.physics_bodies:
        for body in pa["bodies"]:
            bn = bmap.get(body["bone"].lower())
            if bn is None:
                missing.add(body["bone"])
                continue
            Bw = arm.matrix_world @ arm.data.bones[bn].matrix_local
            for k, sh in enumerate(body["shapes"]):
                v, f = _shape_mesh(sh, scale)
                me = bpy.data.meshes.new("%s.%s" % (pa["name"], bn))
                me.from_pydata(v.tolist(), [], [tuple(x) for x in f])
                me.update()
                obj = bpy.data.objects.new("%s.%s%s" % (pa["name"], bn, "" if len(body["shapes"]) == 1 else ".%d" % (k + 1)), me)
                coll.objects.link(obj)
                obj.display_type = 'WIRE'
                obj.hide_render = True
                obj["ue_physics"] = "body"
                obj["ue_bone"] = bn
                obj["ue_shape"] = sh["type"]
                obj["ue_source"] = pa["path"]
                obj["ue_export"] = body["name"]
                obj["ue_shape_index"] = int(sh.get("idx", -1))
                obj["ue_scale"] = float(scale)
                if body["no_collision"]:
                    obj["ue_collision_disabled"] = True
                _parent_to_bone(obj, arm, bn, Bw @ _bl_matrix_from_ue(sh["matrix"], scale))
                made += 1
    if opt.physics_constraints:
        for c in pa["constraints"]:
            b1, b2 = bmap.get(c["bone1"].lower()), bmap.get(c["bone2"].lower())
            if b1 is None or b2 is None:
                missing.add(c["bone1"] if b1 is None else c["bone2"])
                continue
            obj = bpy.data.objects.new("%s.Joint.%s" % (pa["name"], c["name"]), None)
            obj.empty_display_type = 'ARROWS'
            obj.empty_display_size = 4.0 * scale
            coll.objects.link(obj)
            obj["ue_physics"] = "constraint"
            obj["ue_source"] = pa["path"]
            obj["ue_export"] = c["export"]
            obj["ue_scale"] = float(scale)
            obj["ue_bone1"] = b1                       # child (the bone the frame is attached to)
            obj["ue_bone2"] = b2                       # parent
            Bw = arm.matrix_world @ arm.data.bones[b1].matrix_local
            _parent_to_bone(obj, arm, b1, Bw @ _bl_matrix_from_ue(c["frame1"], scale))
            made += 1
    if missing:
        report({'WARNING'}, "%s: bones not in the armature (skipped): %s" % (pa["name"], ", ".join(sorted(missing)[:8])))
    return made


# ==========================================================================
# Exporter: package repacking
# ==========================================================================
# A cooked package from this game is [header][export 0][export 1]...[bulk payload region][4-byte tag]; the header ends at
# TotalHeaderSize and holds the name / import / export tables. Exports are patched in a copy of the source package:
# the header bytes stay as they are, only each export's SerialSize / SerialOffset (and BulkDataStartOffset) are
# recomputed. A package with a separate .uexp is written back as .uasset (header) + .uexp (the rest).
def _scan_summary(d):
    """Positions of the offset fields of a UE4 package summary -> dict (see FPackageFileSummary)."""
    p = 0

    def i32():
        nonlocal p
        v = struct.unpack_from('<i', d, p)[0]
        p += 4
        return v

    def fstr():
        nonlocal p
        n = i32()
        p += n if n > 0 else -2 * n

    F = {}
    if struct.unpack_from('<I', d, 0)[0] != PACKAGE_TAG:
        raise ValueError("not a UE4 package")
    p = 4
    legacy = i32()
    if legacy != -4:
        i32()
    ue4 = i32()
    i32()
    if legacy <= -2:
        for _ in range(i32()):
            p += 20
            if legacy > -6:
                fstr()
    ue = ue4 or 517
    F["total_header"] = p
    i32()
    fstr()
    flags = struct.unpack_from('<I', d, p)[0]
    p += 4
    p += 8                                          # name count / offset
    if ue >= 516 and not (flags & 0x80000000):
        fstr()
    if ue >= 459:
        p += 8
    F["export_off"] = p + 4
    p += 8
    p += 8                                          # imports
    p += 4                                          # depends
    if ue >= 384:
        p += 8
    if ue >= 510:
        p += 4
    p += 4                                          # thumbnail table
    p += 16                                         # guid
    p += 8 * i32()                                  # generations
    return F, p, legacy, ue


def _scan_summary_tail(d):
    """Position of BulkDataStartOffset (int64) in the summary."""
    F, p, legacy, ue = _scan_summary(d)

    def i32():
        nonlocal p
        v = struct.unpack_from('<i', d, p)[0]
        p += 4
        return v

    def fstr():
        nonlocal p
        n = i32()
        p += n if n > 0 else -2 * n

    for _ in range(2 if ue >= 444 else 1):
        p += 10
        fstr()
    p += 4
    p += 16 * i32()
    p += 4
    for _ in range(i32()):
        fstr()
    if legacy > -7:
        p += 4
    p += 4                                          # asset registry data offset
    return p                                        # BulkDataStartOffset


class PackagePatch:
    """Rebuild a package with some exports replaced. new_blobs: {export index: bytes}; payload: bytes of the bulk
    region that follows the exports (None keeps the original region)."""

    def __init__(self, pkg):
        self.pkg = pkg
        self.d = pkg.data
        self.uexp = os.path.exists(os.path.splitext(pkg.path)[0] + ".uexp")
        F, _p, _l, _u = _scan_summary(self.d)
        self.export_table = struct.unpack_from('<i', self.d, F["export_off"])[0]
        self.bulk_field = _scan_summary_tail(self.d) + 8
        self.hdr = pkg.total_header_size
        ex = pkg.exports
        self.gaps = []
        pos = self.hdr
        for e in ex:
            self.gaps.append(self.d[pos:e["offset"]] if e["offset"] > pos else b"")
            pos = e["offset"] + e["size"]
        self.tail = self.d[pos:]                  # bulk payload region + package tag
        self.exports_end = pos
        self.tag = self.d[-4:]
        self.bulk_start = struct.unpack_from('<q', self.d, self.bulk_field)[0]
        if self.bulk_start != self.exports_end and self.bulk_start != len(self.d) - 4 - (len(self.tail) - 4):
            self.bulk_start = -1                              # unknown layout: leave the field alone

    def build(self, new_blobs, payload=None):
        """-> (header_bytes, body_bytes); body = exports + payload + tag."""
        hdr = bytearray(self.d[:self.hdr])
        body = bytearray()
        pos = self.hdr
        for i, e in enumerate(self.pkg.exports):
            gap = self.gaps[i]
            body += gap
            pos += len(gap)
            blob = new_blobs.get(i)
            if blob is None:
                blob = self.d[e["offset"]:e["offset"] + e["size"]]
            ent = self.export_table + 104 * i
            struct.pack_into('<qq', hdr, ent + 28, len(blob), pos)
            body += blob
            pos += len(blob)
        if self.bulk_start == self.exports_end:           # bulk region starts where the exports end
            struct.pack_into('<q', hdr, self.bulk_field, pos)
        if payload is None:
            body += self.tail
        else:
            body += payload + self.tag
        return bytes(hdr), bytes(body)

    def write(self, out_path, new_blobs, payload=None):
        hdr, body = self.build(new_blobs, payload)
        os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
        if self.uexp:
            with open(out_path, "wb") as f:
                f.write(hdr)
            with open(os.path.splitext(out_path)[0] + ".uexp", "wb") as f:
                f.write(body)
        else:
            with open(out_path, "wb") as f:
                f.write(hdr + body)


# ==========================================================================
# Exporter: texture encoding (BC1 / BC3 / BC5 / BGRA8 / G8) and Texture2D rebuild
# ==========================================================================
def _to_blocks(img):
    """(h, w, c) -> (n_blocks, 16, c); edge texels are replicated up to a multiple of 4."""
    h, w, c = img.shape
    ph, pw = (-h) % 4, (-w) % 4
    if ph or pw:
        img = np.pad(img, ((0, ph), (0, pw), (0, 0)), mode='edge')
    h, w = img.shape[:2]
    return img.reshape(h // 4, 4, w // 4, 4, c).transpose(0, 2, 1, 3, 4).reshape(-1, 16, c)


def _code565(rgb):
    """float (n,3) 0..255 -> uint16 RGB565 code"""
    r = np.clip(np.rint(rgb[:, 0] * 31.0 / 255.0), 0, 31).astype(np.uint16)
    g = np.clip(np.rint(rgb[:, 1] * 63.0 / 255.0), 0, 63).astype(np.uint16)
    b = np.clip(np.rint(rgb[:, 2] * 31.0 / 255.0), 0, 31).astype(np.uint16)
    return (r << 11) | (g << 5) | b


def _bc1_encode(blk, use_alpha):
    """blk (n,16,4) uint8 RGBA -> (n,8) uint8. Endpoints = inset bounding box of the block's colours (like stb_dxt's
    quick mode); with use_alpha, blocks that contain texels with alpha < 128 use the 3-colour + transparent mode."""
    n = len(blk)
    out = np.empty((n, 8), np.uint8)
    for a in range(0, n, 1 << 15):
        out[a:a + (1 << 15)] = _bc1_encode_chunk(blk[a:a + (1 << 15)], use_alpha)
    return out


def _bc1_encode_chunk(blk, use_alpha):
    n = len(blk)
    rgb = blk[:, :, :3].astype(np.float32)
    trans = (blk[:, :, 3] < 128) if use_alpha else np.zeros((n, 16), bool)
    has_t = trans.any(axis=1)
    big = np.float32(1e9)
    opaque = ~trans
    lo = np.where(opaque[:, :, None], rgb, big).min(axis=1)
    hi = np.where(opaque[:, :, None], rgb, -big).max(axis=1)
    allt = ~opaque.any(axis=1)
    lo[allt] = 0
    hi[allt] = 0
    inset = (hi - lo) / 16.0
    hi4, lo4 = hi - inset, lo + inset
    hi4 = np.where(has_t[:, None], hi, hi4)         # 3-colour mode: no inset (endpoints are exact)
    lo4 = np.where(has_t[:, None], lo, lo4)
    cmax, cmin = _code565(hi4), _code565(lo4)
    c0 = np.where(has_t, np.minimum(cmax, cmin), np.maximum(cmax, cmin))     # 4-colour: c0 > c1; 3-colour: c0 <= c1
    c1 = np.where(has_t, np.maximum(cmax, cmin), np.minimum(cmax, cmin))
    p0, p1 = _expand565(c0).astype(np.int32), _expand565(c1).astype(np.int32)
    pal = np.empty((n, 4, 3), np.int32)
    pal[:, 0], pal[:, 1] = p0, p1
    pal[:, 2] = np.where(has_t[:, None], (p0 + p1) // 2, (2 * p0 + p1 + 1) // 3)
    pal[:, 3] = np.where(has_t[:, None], 0, (p0 + 2 * p1 + 1) // 3)
    d = ((rgb[:, :, None, :] - pal[:, None, :, :].astype(np.float32)) ** 2).sum(axis=3)      # (n,16,4)
    d[:, :, 3] = np.where(has_t[:, None], np.inf, d[:, :, 3])
    idx = d.argmin(axis=2).astype(np.uint32)
    idx[trans] = 3
    same = (c0 == c1) & ~has_t
    idx[same] = 0
    bits = (idx << _SHIFTS16).sum(axis=1).astype(np.uint32)
    out = np.empty((n, 8), np.uint8)
    out[:, 0], out[:, 1] = c0 & 255, c0 >> 8
    out[:, 2], out[:, 3] = c1 & 255, c1 >> 8
    out[:, 4:8] = bits[:, None].view(np.uint8).reshape(n, 4) if False else np.stack(
        [(bits >> (8 * k)) & 255 for k in range(4)], axis=1).astype(np.uint8)
    return out


def _bc4_encode(v):
    """v (n,16) uint8 -> (n,8) uint8: 8-value mode, endpoints = block max / min."""
    n = len(v)
    out = np.zeros((n, 8), np.uint8)
    for a in range(0, n, 1 << 15):
        vv = v[a:a + (1 << 15)].astype(np.float32)
        a0, a1 = vv.max(axis=1), vv.min(axis=1)
        pal = np.empty((len(vv), 8), np.float32)
        pal[:, 0], pal[:, 1] = a0, a1
        for i in range(1, 7):
            pal[:, i + 1] = ((7 - i) * a0 + i * a1) / 7.0
        pal = np.rint(pal)
        idx = np.abs(vv[:, :, None] - pal[:, None, :]).argmin(axis=2).astype(np.uint64)
        idx[(a0 == a1)] = 0
        bits = (idx << (3 * np.arange(16, dtype=np.uint64))).sum(axis=1)
        o = out[a:a + (1 << 15)]
        o[:, 0], o[:, 1] = a0.astype(np.uint8), a1.astype(np.uint8)
        for k in range(6):
            o[:, 2 + k] = ((bits >> np.uint64(8 * k)) & np.uint64(255)).astype(np.uint8)
    return out


def encode_pixels(fmt, rgba):
    """rgba (h,w,4) uint8 (top row first) -> bytes of one mip in pixel format fmt (inverse of decode_pixels)."""
    h, w = rgba.shape[:2]
    if fmt == "PF_B8G8R8A8":
        return np.ascontiguousarray(rgba[:, :, [2, 1, 0, 3]]).tobytes()
    if fmt == "PF_G8":
        return np.ascontiguousarray(rgba[:, :, 0]).tobytes()
    blk = _to_blocks(rgba)
    if fmt == "PF_DXT1":
        return _bc1_encode(blk, True).tobytes()
    if fmt == "PF_DXT5":
        col = _bc1_encode(blk, False)
        al = _bc4_encode(blk[:, :, 3])
        return np.concatenate([al, col], axis=1).tobytes()
    if fmt == "PF_BC5":
        return np.concatenate([_bc4_encode(blk[:, :, 0]), _bc4_encode(blk[:, :, 1])], axis=1).tobytes()
    raise ValueError("cannot encode " + fmt)


def make_mips(rgba, normal_map=False):
    """Box-filtered mip chain down to 1x1 (list of (h, w, 4) uint8 arrays, level 0 first)."""
    mips = [rgba]
    cur = rgba
    while cur.shape[0] > 1 or cur.shape[1] > 1:
        h, w = cur.shape[:2]
        x = cur.astype(np.float32)
        if h % 2:
            x = np.concatenate([x, x[-1:]], axis=0)
        if w % 2:
            x = np.concatenate([x, x[:, -1:]], axis=1)
        if h == 1:
            x = np.concatenate([x, x], axis=0)
        if w == 1:
            x = np.concatenate([x, x], axis=1)
        if normal_map:
            v = x[:, :, :3] / 127.5 - 1.0
            v[:, :, 2] = np.sqrt(np.clip(1.0 - v[:, :, 0] ** 2 - v[:, :, 1] ** 2, 0, 1))
            v = (v[0::2, 0::2] + v[1::2, 0::2] + v[0::2, 1::2] + v[1::2, 1::2])
            v /= np.maximum(np.linalg.norm(v, axis=2, keepdims=True), 1e-6)
            nxt = np.empty(v.shape[:2] + (4,), np.float32)
            nxt[:, :, :3] = (v + 1.0) * 127.5
            nxt[:, :, 3] = 255
        else:
            nxt = (x[0::2, 0::2] + x[1::2, 0::2] + x[0::2, 1::2] + x[1::2, 1::2]) * 0.25
        cur = np.clip(np.rint(nxt), 0, 255).astype(np.uint8)
        mips.append(cur)
    return mips


def build_texture_export(pkg, exp, rgba, fmt=None):
    """Replace the pixels of a cooked Texture2D export. rgba (h,w,4) uint8, top row first.
    -> (new export blob, payload bytes for the bulk region). The properties and the layout conventions of the template are
    kept: the mips the template stored in the bulk region (flags 0x401) go to the region again, the small tail mips stay
    inline (flags 0x48), a template with mips in a .ubulk is rewritten with all mips inline."""
    blob = pkg.export_blob(exp)
    r = Reader(blob)
    read_tagged(pkg, r, len(blob))
    p0 = r.p
    p = p0
    if struct.unpack_from('<i', blob, p)[0]:
        p += 16
    p += 8
    if struct.unpack_from('<i', blob, p)[0] != 1:
        raise ValueError("%s is not a cooked texture" % exp["name"])
    head_end = p + 4 + 16                            # cooked flag, pixel format FName, skip offset
    p = head_end
    sx, sy, packed = struct.unpack_from('<3i', blob, p)
    p += 12
    n = struct.unpack_from('<i', blob, p)[0]
    old_fmt = blob[p + 4:p + 4 + n - 1].decode("latin-1")
    p += 4 + n
    first, nmips = struct.unpack_from('<2i', blob, p)
    p += 8
    inline_tail = 0                                  # how many trailing mips the template keeps inline
    for _ in range(nmips):
        cooked, flags, cnt, sod = struct.unpack_from('<4i', blob, p)
        p += 24
        if flags & 0x40 or not (flags & 0x501):
            inline_tail += 1
            p += sod
        else:
            inline_tail = 0
        p += 12
    tail = blob[p:]
    fmt = fmt or old_fmt
    if fmt == "PF_DXT3":
        fmt = "PF_DXT5"
    if fmt not in ("PF_DXT1", "PF_DXT5", "PF_BC5", "PF_B8G8R8A8", "PF_G8"):
        fmt = "PF_B8G8R8A8"
    h, w = rgba.shape[:2]
    mips = make_mips(rgba, normal_map=(fmt == "PF_BC5"))
    datas = [encode_pixels(fmt, mm) for mm in mips]
    k_inline = max(1, min(inline_tail, len(mips))) if inline_tail else 0
    if inline_tail == 0:                            # everything inline in the template
        k_inline = len(mips)
    out = bytearray(blob[:head_end])
    skip_pos = head_end - 8
    out += struct.pack('<3i', w, h, packed)
    fb = fmt.encode("latin-1") + b"\0"
    out += struct.pack('<i', len(fb)) + fb
    out += struct.pack('<2i', 0, len(mips))
    payload = bytearray()
    for i, (mm, d) in enumerate(zip(mips, datas)):
        mh, mw = mm.shape[:2]
        if i >= len(mips) - k_inline:               # inline mip
            out += struct.pack('<4i', 1, 0x48 if inline_tail else 0x40, len(d), len(d))
            out += struct.pack('<q', exp["offset"] + len(out) + 8) + d
        else:
            out += struct.pack('<4i', 1, 0x401, len(d), len(d)) + struct.pack('<q', len(payload))
            payload += d
        out += struct.pack('<3i', mw, mh, 1)
    struct.pack_into('<q', out, skip_pos, exp["offset"] + len(out) + 4)
    out += tail
    return bytes(out), bytes(payload)


# ==========================================================================
# Exporter: in-place patching of physics assets and meshes
# ==========================================================================
_BINARY_STRUCTS = set(_INPUT_STRUCTS) | {"LinearColor", "Vector", "Rotator", "Vector2D", "Quat", "Vector4", "Plane",
                                         "Color", "Guid"}


def walk_tagged(pkg, blob, p, end, depth=0):
    """Like read_tagged but returns the byte positions: {name: {"t": tag, "pos": value offset, "fields": {...} |
    "elems": [{...}] }}, and the position after the property list."""
    r = Reader(blob, p)
    out = {}
    while r.p + 12 <= end:
        t = read_tag_header(pkg, r)
        if t is None:
            break
        start = r.p
        node = {"t": t, "pos": start}
        try:
            if t["type"] == "StructProperty" and t["struct"] not in _BINARY_STRUCTS and depth < 6:
                node["fields"], _ = walk_tagged(pkg, blob, start, start + t["size"], depth + 1)
            elif t["type"] == "ArrayProperty" and t.get("inner") == "StructProperty" and depth < 6:
                n = struct.unpack_from('<i', blob, start)[0]
                r2 = Reader(blob, start + 4)
                it = read_tag_header(pkg, r2)
                q = r2.p
                elems = []
                if it["struct"] not in _BINARY_STRUCTS:
                    for _ in range(n):
                        f, q = walk_tagged(pkg, blob, q, start + t["size"], depth + 1)
                        elems.append(f)
                node["elems"] = elems
        except Exception:
            pass
        r.p = start + t["size"]
        key = t["name"] if t["index"] == 0 else "%s[%d]" % (t["name"], t["index"])
        out[key] = node
    return out, r.p


def _ue_rotator_from_matrix(R):
    """Inverse of ue_rotator_matrix: 3x3 -> (pitch, yaw, roll) degrees."""
    R = np.asarray(R, float)
    x = R[:, 0]
    pitch = math.atan2(x[2], math.hypot(x[0], x[1]))
    yaw = math.atan2(x[1], x[0])
    sy = np.array([-math.sin(yaw), math.cos(yaw), 0.0])
    roll = math.atan2(float(np.dot(R[:, 2], sy)), float(np.dot(R[:, 1], sy)))
    return (math.degrees(pitch), math.degrees(yaw), math.degrees(roll))


def _put_f32s(buf, pos, vals, old, tol, notes, what):
    """Write floats at pos when they differ from the stored values (old) by more than tol. Returns True if written."""
    if old is not None and all(abs(a - b) <= tol * max(1.0, abs(b)) for a, b in zip(vals, old)):
        return False
    struct.pack_into('<%df' % len(vals), buf, pos, *[float(v) for v in vals])
    return True


def patch_physics_blob(pkg, exp, edits, notes):
    """edits: {"box"|"sphere"|"sphyl": {index: {"matrix": 4x4 UE (cm), "size": (x,y,z) | "radius", "length"}},
               "constraint": {"frame1": 4x4 UE}}. Returns the new export blob (bytes) or None when nothing changed.
    Only properties present in the template are rewritten (default values are not serialized by the engine, so a changed
    value of an absent property cannot be added in place; it is reported)."""
    blob = bytearray(pkg.export_blob(exp))
    tree, _ = walk_tagged(pkg, blob, 0, len(blob))
    r = Reader(blob)
    props = read_tagged(pkg, r, len(blob))
    changed = False

    def setvec(fields, name, vec, tol):
        nonlocal changed
        nd = fields.get(name)
        if nd is None:
            if any(abs(c) > tol for c in vec) and not (name.startswith("PriAxis") and np.allclose(vec, (1, 0, 0), atol=1e-4)) \
                    and not (name.startswith("SecAxis") and np.allclose(vec, (0, 0, 1), atol=1e-4)):
                notes.append("%s: %s is at its default in the asset and cannot be changed in place" % (exp["name"], name))
            return
        old = struct.unpack_from('<3f', blob, nd["pos"])
        if _put_f32s(blob, nd["pos"], vec, old, tol, notes, name):
            changed = True

    def setf(fields, name, v, tol):
        nonlocal changed
        nd = fields.get(name)
        if nd is None:
            if abs(v) > tol:
                notes.append("%s: %s is at its default in the asset and cannot be changed in place" % (exp["name"], name))
            return
        old = struct.unpack_from('<f', blob, nd["pos"])
        if _put_f32s(blob, nd["pos"], (v,), old, tol, notes, name):
            changed = True

    if "constraint" in edits:
        di = (tree.get("DefaultInstance") or {}).get("fields")
        if di is not None:
            M = edits["constraint"]["frame1"]
            setvec(di, "Pos1", M[:3, 3], 1e-3)
            pri, sec = M[:3, 0] / (np.linalg.norm(M[:3, 0]) or 1), M[:3, 2] / (np.linalg.norm(M[:3, 2]) or 1)
            setvec(di, "PriAxis1", pri, 1e-4)
            setvec(di, "SecAxis1", sec, 1e-4)
    geom = (tree.get("AggGeom") or {}).get("fields") or {}
    for kind, key in (("box", "BoxElems"), ("sphere", "SphereElems"), ("sphyl", "SphylElems")):
        elems = (geom.get(key) or geom.get("CapsuleElems" if kind == "sphyl" else key) or {}).get("elems") or []
        for i, ed in (edits.get(kind) or {}).items():
            if not 0 <= i < len(elems):
                notes.append("%s: no %s element %d" % (exp["name"], kind, i))
                continue
            f = elems[i]
            M = ed["matrix"]
            setvec(f, "Center", M[:3, 3], 1e-3)
            rot = _ue_rotator_from_matrix(M[:3, :3])
            if "Rotation" in f:
                old = struct.unpack_from('<3f', blob, f["Rotation"]["pos"])
                if not np.allclose(ue_rotator_matrix(*old), M[:3, :3], atol=2e-4):
                    struct.pack_into('<3f', blob, f["Rotation"]["pos"], *[float(a) for a in rot])
                    changed = True
            elif not np.allclose(np.eye(3), M[:3, :3], atol=2e-4):
                notes.append("%s: Rotation is at its default in the asset and cannot be changed in place" % exp["name"])
            if kind == "box":
                for nm, v in zip("XYZ", ed["size"]):
                    setf(f, nm, v, 1e-3)
            else:
                setf(f, "Radius", ed["radius"], 1e-3)
                if kind == "sphyl":
                    setf(f, "Length", ed["length"], 1e-3)
    return bytes(blob) if changed else None


def _pack_n8(v):
    return np.clip(np.rint(v * 127.0), -127, 127).astype(np.int8)


def patch_mesh_blob(blob, md, new, notes, name=""):
    """Write changed vertex data of one mesh export in place (same vertex count / index buffer).
    new: {"pos": (N,3) UE cm | None, "normals": (N,3) | None, "uvs": (N,2) | None, "bones": (N,k) global bone idx | None,
          "weights": (N,k) float 0..1 | None, "mask": bool (N,) vertices present in Blender}. Returns bytes or None."""
    buf = bytearray(blob)
    offs, N = md["offs"], md["offs"]["N"]
    mask = new.get("mask", np.ones(N, bool))
    n_ch = {"pos": 0, "normals": 0, "uvs": 0, "skin": 0}
    if new.get("pos") is not None:
        a = np.frombuffer(buf, '<f4', N * 3, offs["pos"]).reshape(N, 3)
        diff = mask & (np.abs(new["pos"] - a).max(axis=1) > 1e-3)
        if diff.any():
            a2 = np.frombuffer(buf, '<f4', N * 3, offs["pos"]).reshape(N, 3)
            tmp = np.array(a2)
            tmp[diff] = new["pos"][diff]
            buf[offs["pos"]:offs["pos"] + N * 12] = tmp.astype('<f4').tobytes()
            n_ch["pos"] = int(diff.sum())
    lay = offs.get("uv")
    if lay and new.get("normals") is not None and lay["tan_stride"] in (8, 16) and lay["tan_stride"] * N <= len(buf):
        hi = lay["hi_tan"]
        st = lay["tan_stride"]
        dt, sc = ('<i2', 32767.0) if hi else ('<i1', 127.0)
        t = np.frombuffer(buf, dt, N * (st // np.dtype(dt).itemsize), lay["tan"]).reshape(N, -1).astype(np.float32)
        old_n = t[:, 4:7] / sc
        old_n = old_n / np.maximum(np.linalg.norm(old_n, axis=1, keepdims=True), 1e-9)
        nn = new["normals"]
        ang = (old_n * nn).sum(axis=1)
        diff = mask & (ang < 0.9997 if hi else ang < 0.9995)
        if diff.any():
            tx = t[:, 0:3] / sc
            tx2 = tx - nn * (tx * nn).sum(axis=1, keepdims=True)           # keep the tangent perpendicular
            ln = np.linalg.norm(tx2, axis=1, keepdims=True)
            ln[ln < 1e-6] = 1.0
            tx2 /= ln
            t2 = t.copy()
            t2[diff, 0:3] = np.rint(tx2[diff] * sc)
            t2[diff, 4:7] = np.rint(nn[diff] * sc)
            t2 = np.clip(t2, -sc, sc).astype(dt)
            buf[lay["tan"]:lay["tan"] + N * st] = t2.tobytes()
            n_ch["normals"] = int(diff.sum())
    if lay and new.get("uvs") is not None and lay["ntex"] > 0 and lay["uv_stride"] * N <= len(buf):
        dt = '<f4' if lay["full_uv"] else '<f2'
        isz = np.dtype(dt).itemsize
        per = None
        total = None
        try:
            es, cnt = struct.unpack_from('<2i', buf, lay["uv"] - 8)
            total = es * cnt
        except struct.error:
            pass
        if total and total % N == 0:
            per = total // N // isz
            u = np.frombuffer(buf, dt, N * per, lay["uv"]).reshape(N, per).astype(np.float32)
            dd = new["uvs"] - u[:, :2]
            dd = dd - np.rint(dd)                         # whole-tile shifts (wrapped hair UVs) are not changes
            diff = mask & (np.abs(dd).max(axis=1) > (1e-4 if lay["full_uv"] else 2e-3))
            if diff.any():
                u2 = u.copy()
                u2[diff, :2] = u[diff, :2] + dd[diff]     # keep the original tile of the asset
                buf[lay["uv"]:lay["uv"] + total] = u2.astype(dt).tobytes()
                n_ch["uvs"] = int(diff.sum())
    if offs.get("skin") and new.get("bones") is not None:
        ds, stride = offs["skin"]
        k = stride // 2
        arr = np.frombuffer(buf, '<u1', N * stride, ds).reshape(N, stride).copy()
        secs = md.get("sections") or []
        sec_of = np.full(N, -1, np.int64)
        for si, s in enumerate(secs):
            sec_of[s["bv"]:s["bv"] + s["nv"]] = si
        old_local, old_w = arr[:, :k], arr[:, k:]
        nb, nw = new["bones"], new["weights"]
        kk = min(k, nb.shape[1])
        changed_v = 0
        for v in np.nonzero(mask)[0]:
            si = sec_of[v]
            if si < 0:
                continue
            lut = secs[si]["bonemap"]
            pairs = [(int(b), float(w)) for b, w in zip(nb[v, :kk], nw[v, :kk]) if w > 0]
            inv = {int(g): li for li, g in enumerate(lut)}
            ok = [(inv[b], w) for b, w in pairs if b in inv]
            if len(ok) < len(pairs):
                notes.append("%s: vertex %d is weighted to a bone outside its section's bone set (influence dropped)" % (name, v))
            if not ok:
                continue
            tot = sum(w for _, w in ok)
            q = np.zeros(k, np.int64)
            ql = np.zeros(k, np.uint8)
            for j, (li, w) in enumerate(sorted(ok, key=lambda x: -x[1])[:k]):
                q[j], ql[j] = int(round(w / tot * 255)), li
            q[0] += 255 - int(q.sum())
            om = {int(a): int(b) for a, b in zip(old_local[v], old_w[v]) if b}
            nm = {int(ql[j]): int(q[j]) for j in range(k) if q[j]}
            if len(om) == len(nm) and all(abs(om.get(a, -99) - b) <= 2 for a, b in nm.items()):
                continue
            arr[v, :k] = ql
            arr[v, k:] = q.astype(np.uint8)
            changed_v += 1
        if changed_v:
            buf[ds:ds + N * stride] = arr.tobytes()
            n_ch["skin"] = changed_v
    return (bytes(buf), n_ch) if any(n_ch.values()) else (None, n_ch)


# ==========================================================================
# Exporter: collect data from Blender and write patched .uasset files
# ==========================================================================
_MIR = np.diag([1.0, -1.0, 1.0, 1.0])


def _blender_img_rgba(img):
    w, h = img.size
    buf = np.empty(w * h * 4, np.float32)
    img.pixels.foreach_get(buf)
    return np.clip(np.rint(buf.reshape(h, w, 4)[::-1] * 255.0), 0, 255).astype(np.uint8)


def _find_export(pkg, cls, name=None):
    for e in pkg.exports:
        if pkg.class_name(e) == cls and (name is None or e["name"] == name):
            return e
    return None


def _decompose_local(L, scale):
    """Blender 4x4 (relative to the bone) -> (UE 4x4 without scale in cm, scale vector)."""
    L = np.array([list(r) for r in L], float)
    S = np.linalg.norm(L[:3, :3], axis=0)
    S[S == 0] = 1.0
    M = np.eye(4)
    M[:3, :3] = L[:3, :3] / S
    M[:3, 3] = L[:3, 3] / scale
    return _MIR @ M @ _MIR, S


def collect_physics_edits(objs, notes):
    """objs: Blender objects with ue_physics -> {source path: {export name: edits}}"""
    out = {}
    for o in objs:
        kind, src, ex = o.get("ue_physics"), o.get("ue_source"), o.get("ue_export")
        if not kind or not src or not ex or o.parent is None or o.parent.type != 'ARMATURE':
            continue
        scale = float(o.get("ue_scale", 0.01))
        arm = o.parent
        bone = arm.data.bones.get(o.parent_bone)
        if bone is None:
            continue
        Bw = arm.matrix_world @ bone.matrix_local
        L = Bw.inverted() @ o.matrix_world
        M, S = _decompose_local(L, scale)
        ed = out.setdefault(src, {}).setdefault(ex, {})
        if kind == "constraint":
            ed["constraint"] = {"frame1": M}
            continue
        shp, idx = o.get("ue_shape"), int(o.get("ue_shape_index", -1))
        if shp not in ("box", "sphere", "sphyl") or idx < 0:
            continue
        co = np.empty(len(o.data.vertices) * 3, np.float32)
        o.data.vertices.foreach_get("co", co)
        co = co.reshape(-1, 3)
        dim = (co.max(axis=0) - co.min(axis=0)) * S / scale
        if shp == "box":
            e = {"matrix": M, "size": tuple(float(x) for x in dim)}
        else:
            r = float(max(dim[0], dim[1]) * 0.5)
            e = {"matrix": M, "radius": r, "length": max(0.0, float(dim[2]) - 2 * r) if shp == "sphyl" else 0.0}
        ed.setdefault(shp, {})[idx] = e
    return out


def _loop_normals(mesh):
    n = np.empty(len(mesh.loops) * 3, np.float32)
    try:
        mesh.corner_normals.foreach_get("vector", n)
    except AttributeError:
        mesh.calc_normals_split()
        mesh.loops.foreach_get("normal", n)
    return n.reshape(-1, 3)


def collect_mesh_object(o, md, bone_idx, N, acc, notes):
    """Fill the per-vertex arrays acc from one Blender object (vertices found through the ue_vid attribute)."""
    me = o.data
    attr = me.attributes.get("ue_vid")
    if attr is None:
        notes.append("%s: no ue_vid attribute (not created by this importer version), skipped" % o.name)
        return
    nv = len(me.vertices)
    vid = np.empty(nv, np.int32)
    attr.data.foreach_get("value", vid)
    ok = (vid >= 0) & (vid < N)
    first = np.zeros(nv, bool)
    _, fi = np.unique(np.where(ok, vid, -1 - np.arange(nv)), return_index=True)
    first[fi] = True
    ok &= first
    if ok.sum() < nv:
        notes.append("%s: %d vertices without a valid / unique ue_vid (added or duplicated vertices) are not exported"
                     % (o.name, int(nv - ok.sum())))
    T = np.array([list(r) for r in (o.matrix_basis if o.parent is None else o.matrix_basis.__class__.Identity(4))], float)
    co = np.empty(nv * 3, np.float32)
    me.vertices.foreach_get("co", co)
    co = co.reshape(-1, 3).astype(np.float64)
    co = co @ T[:3, :3].T + T[:3, 3]
    scale = float(o.get("ue_scale", 0.0)) or acc["scale"]
    ue = co * np.array([1.0, -1.0, 1.0]) / scale
    v = vid[ok]
    acc["pos"][v] = ue[ok]
    acc["mask"][v] = True
    # normals (corner normals averaged per vertex)
    try:
        ln = _loop_normals(me)
        lv = np.empty(len(me.loops), np.int32)
        me.loops.foreach_get("vertex_index", lv)
        s = np.zeros((nv, 3))
        np.add.at(s, lv, ln)
        nrm = np.linalg.norm(s, axis=1, keepdims=True)
        nrm[nrm == 0] = 1
        s = (s / nrm) @ T[:3, :3].T * np.array([1.0, -1.0, 1.0])
        s /= np.maximum(np.linalg.norm(s, axis=1, keepdims=True), 1e-9)
        acc["normals"][v] = s[ok]
    except Exception as e:
        notes.append("%s: normals not exported (%s)" % (o.name, e))
    # UVs (first loop of each vertex, v flipped back)
    if me.uv_layers:
        uv = np.empty(len(me.loops) * 2, np.float32)
        me.uv_layers[0].data.foreach_get("uv", uv)
        uv = uv.reshape(-1, 2)
        lv = np.empty(len(me.loops), np.int32)
        me.loops.foreach_get("vertex_index", lv)
        pv = np.zeros((nv, 2), np.float32)
        seen = np.zeros(nv, bool)
        firstloop = np.full(nv, -1)
        for li in range(len(lv) - 1, -1, -1):          # first loop wins
            firstloop[lv[li]] = li
        has = firstloop >= 0
        pv[has] = uv[firstloop[has]]
        pv[:, 1] = 1.0 - pv[:, 1]
        acc["uvs"][v] = pv[ok]
    # skin weights
    if o.vertex_groups and bone_idx:
        gname = {g.index: bone_idx.get(g.name.lower(), -1) for g in o.vertex_groups}
        K = acc["bones"].shape[1]
        for i in np.nonzero(ok)[0]:
            gs = sorted(((gname.get(g.group, -1), g.weight) for g in me.vertices[int(i)].groups if g.weight > 0),
                        key=lambda x: -x[1])
            gs = [(b, w) for b, w in gs if b >= 0][:K]
            if gs:
                tot = sum(w for _, w in gs)
                for j, (b, w) in enumerate(gs):
                    acc["bones"][vid[i], j] = b
                    acc["weights"][vid[i], j] = w / tot
                acc["has_skin"] = True


def collect_morph_deltas(objs, N, scale_default, notes):
    """Shape keys of the Blender objects -> {morph name: (deltas (N,3) UE cm, mask (N,))} (key minus reference key)."""
    out = {}
    for o in objs:
        me = o.data
        sk = me.shape_keys
        attr = me.attributes.get("ue_vid")
        if sk is None or attr is None or len(sk.key_blocks) < 2:
            continue
        nv = len(me.vertices)
        vid = np.empty(nv, np.int32)
        attr.data.foreach_get("value", vid)
        ok = (vid >= 0) & (vid < N)
        scale = float(o.get("ue_scale", 0.0)) or scale_default
        T = np.array([list(r) for r in (o.matrix_basis if o.parent is None else o.matrix_basis.__class__.Identity(4))], float)
        base = np.empty(nv * 3, np.float32)
        sk.reference_key.data.foreach_get("co", base)
        base = base.reshape(-1, 3).astype(np.float64)
        for kb in sk.key_blocks:
            if kb == sk.reference_key:
                continue
            co = np.empty(nv * 3, np.float32)
            kb.data.foreach_get("co", co)
            d = (co.reshape(-1, 3).astype(np.float64) - base) @ T[:3, :3].T * np.array([1.0, -1.0, 1.0]) / scale
            dense, mask = out.setdefault(kb.name, (np.zeros((N, 3)), np.zeros(N, bool)))
            dense[vid[ok]] = d[ok]
            mask[vid[ok]] = True
    return out


def _ue_vertex_normals(pos, faces):
    """Area-weighted vertex normals of UE positions (N,3) with triangles (T,3), sign as stored in the morph tangent deltas."""
    a, b, c = pos[faces[:, 0]], pos[faces[:, 1]], pos[faces[:, 2]]
    fn = np.cross(b - a, c - a)
    n = np.zeros_like(pos, dtype=np.float64)
    for k in range(3):
        np.add.at(n, faces[:, k], fn)
    return -n / np.maximum(np.linalg.norm(n, axis=1, keepdims=True), 1e-12)


def patch_morph_blob(pkg, exp, dense, mask, notes, md=None, cur_pos=None):
    """Rewrite the PositionDelta of the deltas stored in a MorphTarget export (same vertex set, same size)."""
    blob = bytearray(pkg.export_blob(exp))
    r = Reader(blob)
    read_tagged(pkg, r, len(blob))
    p = r.p + 4 + 2
    n = struct.unpack_from('<i', blob, p + 4)[0]
    dt = np.dtype([('p', '<f4', 3), ('t', '<f4', 3), ('i', '<u4')])
    d = np.frombuffer(blob, dt, n, p + 8).copy()
    idx = d['i'].astype(np.int64)
    ok = (idx < len(mask)) & mask[np.minimum(idx, len(mask) - 1)]
    new = dense[np.minimum(idx, len(mask) - 1)]
    diff = ok & (np.abs(new - d['p']).max(axis=1) > 2e-3)
    # vertices that were not part of the original morph but moved now cannot be added without resizing the export
    moved = mask & (np.abs(dense).max(axis=1) > 2e-3)
    moved[idx[idx < len(mask)]] = False
    if moved.any():
        notes.append("%s: %d vertices outside the original morph moved; not exported (the vertex set is fixed)"
                     % (exp["name"], int(moved.sum())))
    if not diff.any():
        return None
    if md is not None and cur_pos is not None:
        # TangentZDelta = change of the vertex normal caused by the morph: old value + (new normal delta - old normal delta),
        # both computed from the geometry (matches the stored deltas with a correlation of ~0.98 on the game's morphs)
        N, faces = len(cur_pos), md["faces"]
        okk = idx < N
        base0 = md["pos"].astype(np.float64)
        key0 = base0.copy()
        key0[idx[okk]] += d['p'][okk]
        key1 = cur_pos + np.where(mask[:, None], dense, 0.0)
        dn0 = _ue_vertex_normals(key0, faces) - _ue_vertex_normals(base0, faces)
        dn1 = _ue_vertex_normals(key1, faces) - _ue_vertex_normals(cur_pos, faces)
        t = d['t'].astype(np.float64)
        upd = okk & (np.abs((dn1 - dn0)[np.minimum(idx, N - 1)]).max(axis=1) > 1e-3)
        t[upd] += (dn1 - dn0)[idx[upd]]
        d['t'] = t.astype(np.float32)
    d['p'][diff] = new[diff]
    blob[p + 8:p + 8 + n * 28] = d.tobytes()
    return bytes(blob)


def export_assets(context, directory, do_tex, do_phys, do_mesh, only_changed, report, do_morph=True):
    """Write patched copies of every imported asset that was changed in the scene. Returns the list of written files."""
    notes, written = [], []
    os.makedirs(directory, exist_ok=True)

    def out_path(src):
        return os.path.join(directory, os.path.basename(src))

    def finish(pkg, blobs, payload, label):
        if not blobs:
            return
        pp = PackagePatch(pkg)
        dst = out_path(pkg.path)
        pp.write(dst, blobs, payload)
        written.append(dst)
        report({'INFO'}, "Exported %s: %s" % (label, dst))

    # ---- textures
    if do_tex:
        for img in bpy.data.images:
            src = img.get("ue_source")
            if not src or not os.path.exists(src) or img.size[0] == 0:
                continue
            try:
                pkg = Package(src)
                exp = _find_export(pkg, "Texture2D")
                if exp is None:
                    continue
                rgba = _blender_img_rgba(img)
                if only_changed:
                    ref = decode_texture_package(pkg, src)
                    if ref is not None and ref[2].shape == rgba.shape and \
                            np.abs(ref[2].astype(np.int16) - rgba).max() <= 1:
                        continue
                blob, payload = build_texture_export(pkg, exp, rgba)
                finish(pkg, {pkg.exports.index(exp): blob}, payload, "texture " + img.name)
            except Exception as e:
                notes.append("texture %s: %s" % (img.name, e))
    # ---- physics assets
    if do_phys:
        objs = [o for o in bpy.data.objects if o.get("ue_physics") and o.get("ue_source")]
        for src, per_exp in collect_physics_edits(objs, notes).items():
            try:
                pkg = Package(src)
                blobs = {}
                for exp in pkg.exports:
                    ed = per_exp.get(exp["name"])
                    if ed:
                        b = patch_physics_blob(pkg, exp, ed, notes)
                        if b is not None:
                            blobs[pkg.exports.index(exp)] = b
                if blobs or not only_changed:
                    finish(pkg, blobs, None, "physics asset " + os.path.basename(src))
                else:
                    pass
            except Exception as e:
                notes.append("physics asset %s: %s" % (os.path.basename(src), e))
    # ---- meshes
    if do_mesh:
        groups = {}
        for o in bpy.data.objects:
            if o.type == 'MESH' and o.get("ue_source") and o.get("ue_class") in ("StaticMesh", "SkeletalMesh"):
                groups.setdefault((o["ue_source"], o["ue_export"], o["ue_class"]), []).append(o)
        for (src, ename, cls), objs in groups.items():
            try:
                pkg = Package(src)
                exp = _find_export(pkg, cls, ename)
                md = extract_mesh(pkg, exp, cls == "SkeletalMesh")
                if md is None:
                    notes.append("%s: template mesh could not be parsed" % ename)
                    continue
                N = md["offs"]["N"]
                K = 8
                acc = {"pos": md["pos"].astype(np.float64).copy(), "normals": md["normals"].astype(np.float64).copy()
                       if md["normals"] is not None else None,
                       "uvs": md["uvs"].astype(np.float64).copy() if md["uvs"] is not None else None,
                       "bones": np.zeros((N, K), np.int64), "weights": np.zeros((N, K)), "mask": np.zeros(N, bool),
                       "scale": 0.01, "has_skin": False}
                skel = md.get("skeleton")
                bone_idx = {n.lower(): i for i, n in enumerate(skel["names"])} if skel else {}
                for o in objs:
                    collect_mesh_object(o, md, bone_idx, N, acc, notes)
                blob = pkg.export_blob(exp)
                new = {"pos": acc["pos"], "normals": acc["normals"], "uvs": acc["uvs"], "mask": acc["mask"],
                       "bones": acc["bones"] if acc["has_skin"] else None, "weights": acc["weights"]}
                nb, counts = patch_mesh_blob(blob, md, new, notes, ename)
                blobs = {pkg.exports.index(exp): nb} if nb is not None else {}
                if do_morph:
                    deltas = collect_morph_deltas(objs, N, 0.01, notes)
                    me_idx = pkg.exports.index(exp) + 1
                    for e2 in pkg.exports:
                        if pkg.class_name(e2) != "MorphTarget" or e2["name"] not in deltas:
                            continue
                        props2 = read_tagged(pkg, Reader(pkg.export_blob(e2)), e2["size"])
                        if props2.get("BaseSkelMesh") not in (None, me_idx):
                            continue
                        mb = patch_morph_blob(pkg, e2, *deltas[e2["name"]], notes, md, acc["pos"])
                        if mb is not None:
                            blobs[pkg.exports.index(e2)] = mb
                            counts["morphs"] = counts.get("morphs", 0) + 1
                if not blobs and only_changed:
                    continue
                report({'INFO'}, "%s: changed - vertices: positions %d, normals %d, UVs %d, skin weights %d; morph targets %d"
                       % (ename, counts["pos"], counts["normals"], counts["uvs"], counts["skin"], counts.get("morphs", 0)))
                finish(pkg, blobs, None, "mesh " + ename)
            except Exception as e:
                import traceback
                traceback.print_exc()
                notes.append("mesh %s: %s" % (ename, e))
    for n in notes[:40]:
        report({'WARNING'}, n)
    return written


class EXPORT_OT_uasset(bpy.types.Operator):
    """Write patched copies of the imported UE 4.23 assets (textures, physics assets, static / skeletal meshes)"""
    bl_idname = "export_scene.uasset_ue423"
    bl_label = "Export UE 4.23 .uasset (patch)"
    bl_options = {'REGISTER'}

    directory: StringProperty(name="Output Folder", subtype='DIR_PATH',
                              description="Patched .uasset (and .uexp) files are written here, next to nothing else is touched")
    export_textures: BoolProperty(name="Textures", default=True,
                                  description="Re-encode Blender images that came from a Texture2D (BC1/BC3/BC5/BGRA8/G8 as in the original)")
    export_physics: BoolProperty(name="Physics Assets", default=True,
                                 description="Write the wire-frame bodies and constraint empties back into the PhysicsAsset")
    export_meshes: BoolProperty(name="Meshes", default=True,
                                description="Write positions, normals, UVs and skin weights back into Static / Skeletal Meshes "
                                            "(vertex count and triangles must be unchanged)")
    export_morphs: BoolProperty(name="Morph Targets", default=True,
                                description="Write shape key deltas back into the MorphTarget exports of the SkeletalMesh package "
                                            "(shape key names must match; the set of affected vertices is fixed)")
    only_changed: BoolProperty(name="Only Changed Assets", default=True,
                               description="Skip assets whose data is identical to the original")

    def invoke(self, context, event):
        if not self.directory:
            self.directory = _pref(context, "export_dir")
        return context.window_manager.invoke_props_dialog(self, width=420)

    def execute(self, context):
        d = bpy.path.abspath(self.directory)
        if not d:
            self.report({'ERROR'}, "Choose an output folder")
            return {'CANCELLED'}
        w = export_assets(context, d, self.export_textures, self.export_physics, self.export_meshes,
                          self.only_changed, self.report, self.export_morphs)
        self.report({'INFO'}, "%d asset file(s) written to %s" % (len(w), d) if w else "Nothing to export (no changes)")
        return {'FINISHED'}


def menu_func_export(self, context):
    self.layout.operator(EXPORT_OT_uasset.bl_idname, text="UE 4.23 Asset patch (.uasset)")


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
    import_morphs: BoolProperty(
        name="Import Morph Targets", default=True,
        description="Create a shape key for every MorphTarget stored in a SkeletalMesh package (facial expressions etc.). "
                    "Values start at 0; the position deltas are applied to LOD0")
    use_skeleton_asset: BoolProperty(
        name="Use Full Skeleton Asset", default=True,
        description="Build the armature from the shared Skeleton asset (all bones, e.g. unused facial bones) "
                    "instead of only the bones stored in the mesh. Needs the Skeleton .uasset under the Content folder")
    split_mode: EnumProperty(
        name="Split Mesh", default="SECTION",
        items=[("NONE", "One Object", "Import the whole mesh as a single object"),
               ("MATERIAL", "By Material", "One object per material (material slots that share a material are merged)"),
               ("SECTION", "By Triangle Set (Selection)",
                "One object per render section, i.e. per contiguous triangle range the engine draws with one material "
                "(a material can own several sections)")],
        description="Split the imported StaticMesh / SkeletalMesh into several objects. All parts share the armature "
                    "and keep skin weights, UVs, normals and materials. Not used for level (.umap) imports")
    parallel_textures: BoolProperty(
        name="Decode Textures In Parallel", default=True,
        description="Decode a character's .uasset textures on several threads before building its materials (faster). "
                    "Turn off if you run into memory trouble with many 4K textures")
    wrap_hair_uvs: BoolProperty(
        name="Wrap Hair UVs into 0-1", default=True,
        description="The game tiles hair textures, so hair-card UVs lie several tiles outside 0-1. Move every card by whole tiles "
                    "into the 0-1 tile (the repeating texture looks the same, UV editors in other programs show the hair inside the tile)")
    hair_occlusion: BoolProperty(
        name="Bake Hair Root Occlusion", default=True,
        description="Bake the geometric occlusion that darkens the hair roots (about half a second per character; "
                    "off = flat hair colour)")
    physics_bodies: BoolProperty(
        name="Physics: Collision Bodies", default=True,
        description="PhysicsAsset: create the collision shapes (wire boxes, spheres, capsules) as children of their bones")
    physics_constraints: BoolProperty(
        name="Physics: Constraints", default=True,
        description="PhysicsAsset: create an empty at every joint (the constraint frame on the child bone)")
    physics_skeleton: EnumProperty(
        name="Physics: Skeleton", default="AUTO",
        items=[("AUTO", "Use Scene Armature", "Attach to the armature in the scene (active, selected or any) whose bone "
                                              "names match; build one from the constraints if none matches"),
               ("BUILD", "Rebuild From Constraints", "Always create a new skeleton from the constraint offsets")],
        description="PhysicsAsset files do not contain the skeleton. Import the character mesh first so its armature can be used")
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
                            lambda c, p, e, k: import_mesh_export(c, p, e, k, self, self.report, allow_split=False))
            if n == 0:
                return {'CANCELLED'}
            self._report_ctx(ctx)
            self.report({'INFO'}, "Imported level: %d object(s)" % n)
            return {'FINISHED'}

        if "Texture2D" in classes and not classes & {"StaticMesh", "SkeletalMesh"}:
            return self._convert_texture(context, pkg, filepath)

        if "PhysicsAsset" in classes:
            pa = parse_physics_asset(pkg)
            if pa is None or not (pa["bodies"] or pa["constraints"]):
                self.report({'WARNING'}, "Physics asset without bodies or constraints")
                return {'CANCELLED'}
            n = build_physics(os.path.basename(filepath), pa, self, self.report)
            if n == 0:
                self.report({'WARNING'}, "No physics objects created (bones not found?)")
                return {'CANCELLED'}
            self.report({'INFO'}, "Imported physics asset %s: %d bodies, %d constraints" % (
                pa["name"], len(pa["bodies"]), len(pa["constraints"])))
            return {'FINISHED'}

        if "Skeleton" in classes and not classes & {"StaticMesh", "SkeletalMesh"}:
            # A lone Skeleton asset (e.g. CH_Doe_Skeleton): the bone hierarchy and reference pose as an armature.
            skel = parse_skeleton_asset(pkg)
            if skel is None or not skel["names"]:
                self.report({'WARNING'}, "Skeleton asset without a readable reference skeleton")
                return {'CANCELLED'}
            sexp = next(e for e in pkg.exports if pkg.class_name(e) == "Skeleton")
            arm = build_armature(sexp["name"] + "_Armature", skel, self.scale)
            self.report({'INFO'}, "Imported skeleton %s: %d bones" % (sexp["name"], len(skel["names"])))
            return {'FINISHED'}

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
        if ctx.missing_materials:
            self.report({'WARNING'}, "Material file(s) not found, plain grey/white material used - add the .uasset "
                        "(and its textures) to the Content folder: %s" % ", ".join(sorted(ctx.missing_materials)))
        if ctx.missing_parents:
            self.report({'INFO'}, "Parent material(s) not found, switch defaults assumed: %s"
                        % ", ".join(sorted(ctx.missing_parents)))
        if ctx.exported:
            self.report({'INFO'}, "Exported %d texture(s) as %s to %s" % (
                len(ctx.exported), ctx.export_format, ctx.export_dir))
        if ctx.missing_textures:
            self.report({'INFO'}, "%d texture(s) not found on disk (placeholders created): %s" % (
                len(ctx.missing_textures), ", ".join(sorted(ctx.missing_textures)[:6])))


class IMPORT_OT_uasset_texture(bpy.types.Operator, ImportHelper):
    """Import Texture2D .uasset files (UE 4.23) as Blender images"""
    bl_idname = "import_image.uasset_texture_ue423"
    bl_label = "Import Unreal Texture (UE 4.23)"
    bl_options = {'REGISTER', 'UNDO'}

    filename_ext = ".uasset"
    filter_glob: StringProperty(default="*.uasset", options={'HIDDEN'})
    files: CollectionProperty(type=bpy.types.OperatorFileListElement, options={'HIDDEN', 'SKIP_SAVE'})
    directory: StringProperty(subtype='DIR_PATH', options={'HIDDEN', 'SKIP_SAVE'})

    pack: BoolProperty(name="Pack Into .blend", default=True,
                       description="Store the pixels inside the .blend so it needs no image files")
    save_file: BoolProperty(name="Also Save Image File", default=False,
                            description="Write each texture to PNG/TGA/DDS as well")
    texture_format: EnumProperty(name="Format", items=TEXTURE_FORMATS, default="PNG")
    export_dir: StringProperty(name="Save Folder", default="", subtype='DIR_PATH',
                               description="Empty = a 'Textures_Exported' folder next to the .uasset")
    auto_colorspace: BoolProperty(
        name="Auto Colour Space", default=True,
        description="Use Non-Color for textures the game marks as linear (sRGB off, normal maps, masks)")
    use_alpha_channel: BoolProperty(
        name="Keep Alpha", default=True,
        description="Off = alpha is ignored (Alpha Mode: Channel Packed), so colour in transparent texels isn't "
                    "darkened. Many game textures use alpha as a mask, not opacity")

    def draw(self, context):
        lay = self.layout
        lay.prop(self, "pack")
        lay.prop(self, "auto_colorspace")
        lay.prop(self, "use_alpha_channel")
        lay.prop(self, "save_file")
        if self.save_file:
            lay.prop(self, "texture_format")
            lay.prop(self, "export_dir")

    def execute(self, context):
        paths = [os.path.join(self.directory, f.name) for f in self.files] if self.files and self.directory \
            else [self.filepath]
        ok, last = 0, None
        for pth in paths:
            img = self._one(context, pth)
            if img is not None:
                ok += 1
                last = img
        if not ok:
            return {'CANCELLED'}
        # show the last one in an open Image Editor
        for area in context.window.screen.areas if context.window else ():
            if area.type == 'IMAGE_EDITOR':
                area.spaces.active.image = last
        self.report({'INFO'}, "Imported %d texture(s)" % ok)
        return {'FINISHED'}

    def _one(self, context, filepath):
        name = os.path.splitext(os.path.basename(filepath))[0]
        try:
            pkg = Package(filepath)
            exp = next((e for e in pkg.exports if pkg.class_name(e) == "Texture2D"), None)
            if exp is None and any(pkg.class_name(e) == "TextureCube" for e in pkg.exports):
                faces = decode_cube_package(pkg, filepath)
                if faces is None:
                    raise ValueError("unsupported TextureCube format")
                eq = cube_to_equirect(faces, 1024, 512)
                h_, w_ = eq.shape[:2]
                img = bpy.data.images.new(name + " (equirect)", w_, h_, alpha=False, float_buffer=True)
                px = np.ones((h_, w_, 4), np.float32)
                px[..., :3] = eq
                img.pixels.foreach_set(px.ravel())
                if self.pack:
                    try:
                        img.pack()
                    except Exception:
                        pass
                self.report({'INFO'}, "%s: cube map %dx%d per face -> equirectangular %dx%d (Blender world, Y mirrored)" % (
                    name, faces.shape[2], faces.shape[1], w_, h_))
                return img
            if exp is None:
                self.report({'WARNING'}, "%s: no Texture2D / TextureCube in this package (use the mesh/level importer)" % name)
                return None
            props = {}
            try:
                b = pkg.export_blob(exp)
                props = read_tagged(pkg, Reader(b), len(b))
            except Exception:
                pass
            res = decode_texture_package(pkg, filepath, with_raw=True)
            if res is None:
                raise ValueError("unsupported pixel format or no readable mip")
        except Exception as e:
            self.report({'ERROR'}, "%s: %s" % (name, e))
            return None
        w, h, rgba = res[:3]
        old = bpy.data.images.get(name)
        if old is not None and tuple(old.size) != (w, h):
            old.name = name + "_old"
            old = None
        img = old or bpy.data.images.new(name, w, h, alpha=True)
        img["ue_source"] = filepath
        buf = np.empty(rgba.shape, np.float32)
        np.multiply(rgba[::-1], np.float32(1.0 / 255.0), out=buf)
        img.pixels.foreach_set(buf.ravel())
        img.update()
        comp = str(props.get("CompressionSettings"))
        linear = props.get("SRGB", True) is False or comp.endswith(("TC_Normalmap", "TC_Masks"))
        try:
            if self.auto_colorspace and linear:
                img.colorspace_settings.name = 'Non-Color'
            if not self.use_alpha_channel:
                img.alpha_mode = 'CHANNEL_PACKED'
        except Exception:
            pass
        if self.save_file:
            out = bpy.path.abspath(self.export_dir) or os.path.join(os.path.dirname(os.path.abspath(filepath)),
                                                                    "Textures_Exported")
            try:
                path = export_texture_file(out, name, res, self.texture_format)
                self.report({'INFO'}, "%s -> %s" % (name, path))
            except Exception as e:
                self.report({'WARNING'}, "%s: could not save file: %s" % (name, e))
        if self.pack:
            try:
                img.pack()
            except Exception:
                pass
        self.report({'INFO'}, "%s: %dx%d %s%s" % (name, w, h, res[3][3:], " (Non-Color)" if linear else ""))
        return img


class IMPORT_OT_uasset_material(bpy.types.Operator, ImportHelper):
    """Import Material / MaterialInstance .uasset files (UE 4.23) as Blender materials"""
    bl_idname = "import_material.uasset_ue423"
    bl_label = "Import Unreal Material (UE 4.23)"
    bl_options = {'REGISTER', 'UNDO'}

    filename_ext = ".uasset"
    filter_glob: StringProperty(default="*.uasset", options={'HIDDEN'})
    files: CollectionProperty(type=bpy.types.OperatorFileListElement, options={'HIDDEN', 'SKIP_SAVE'})
    directory: StringProperty(subtype='DIR_PATH', options={'HIDDEN', 'SKIP_SAVE'})

    content_root: StringProperty(
        name="Content Folder", default="", subtype='DIR_PATH',
        description="Folder that /Game/ maps to. Empty = the add-on preference, else auto-detected from the file "
                    "location. Parent materials and textures are searched here (and by file name)")
    texture_dir: StringProperty(
        name="Texture Folder", default="", subtype='DIR_PATH',
        description="Folder with textures exported to PNG/TGA/DDS. Searched recursively by texture name")
    flip_normal_green: BoolProperty(name="Flip Normal Green (DirectX)", default=True)
    assign: EnumProperty(
        name="Assign To Selected", default='NONE',
        items=(('NONE', "Don't assign", "Only create the material"),
               ('ACTIVE', "Active slot", "Replace the active material slot of every selected mesh"),
               ('APPEND', "New slot", "Add the material as a new slot on every selected mesh")))
    fake_user: BoolProperty(name="Fake User", default=True,
                            description="Keep the material in the .blend even if nothing uses it")

    def draw(self, context):
        lay = self.layout
        lay.prop(self, "content_root")
        lay.prop(self, "texture_dir")
        lay.prop(self, "flip_normal_green")
        lay.prop(self, "assign")
        lay.prop(self, "fake_user")

    def execute(self, context):
        paths = [os.path.join(self.directory, f.name) for f in self.files] if self.files and self.directory \
            else [self.filepath]
        made = []
        for pth in paths:
            mat = self._one(context, pth)
            if mat is not None:
                made.append(mat)
        if not made:
            return {'CANCELLED'}
        if self.assign != 'NONE':
            for ob in context.selected_objects:
                if ob.type != 'MESH':
                    continue
                for mat in made:
                    if self.assign == 'APPEND' or not ob.data.materials:
                        ob.data.materials.append(mat)
                    else:
                        ob.data.materials[ob.active_material_index if ob.active_material_index < len(
                            ob.data.materials) else 0] = mat
        self.report({'INFO'}, "Imported %d material(s)" % len(made))
        return {'FINISHED'}

    def _one(self, context, filepath):
        name = os.path.splitext(os.path.basename(filepath))[0]
        try:
            pkg = Package(filepath)
        except Exception as e:
            self.report({'ERROR'}, "%s: %s" % (name, e))
            return None
        if not any(pkg.class_name(e) in MATERIAL_CLASSES for e in pkg.exports):
            self.report({'WARNING'}, "%s: no Material / MaterialInstance in this package" % name)
            return None
        ctx = Ctx(filepath, bpy.path.abspath(self.content_root or _pref(context, "content_root")),
                  bpy.path.abspath(self.texture_dir or _pref(context, "texture_dir")))
        ctx.flip_green = self.flip_normal_green
        params = ctx.material_params("/Game/" + name)
        if not params:
            self.report({'ERROR'}, "%s: could not read material parameters" % name)
            return None
        mat = build_material(ctx, name, params)
        mat.use_fake_user = self.fake_user
        fam = material_family(params)
        self.report({'INFO'}, "%s: parent %s -> %s" % (name, params.get("root") or "?", fam or "generic mapping"))
        if ctx.missing_parents:
            self.report({'INFO'}, "%s: parent material not found (%s); switch defaults assumed. Put the parent "
                        ".uasset in the Content folder." % (name, ", ".join(sorted(ctx.missing_parents))))
        if ctx.missing_textures:
            self.report({'WARNING'}, "%s: %d texture(s) not found, placeholders used: %s" % (
                name, len(ctx.missing_textures), ", ".join(sorted(ctx.missing_textures)[:6])))
        return mat


def menu_func(self, context):
    self.layout.operator(IMPORT_OT_uasset.bl_idname, text="Unreal Asset / Map (.uasset, .umap, UE 4.23)")
    self.layout.operator(IMPORT_OT_uasset_texture.bl_idname, text="Unreal Texture (.uasset, UE 4.23)")
    self.layout.operator(IMPORT_OT_uasset_material.bl_idname, text="Unreal Material / Instance (.uasset, UE 4.23)")


def register():
    bpy.utils.register_class(UASSET_AddonPreferences)
    bpy.utils.register_class(IMPORT_OT_uasset)
    bpy.utils.register_class(IMPORT_OT_uasset_texture)
    bpy.utils.register_class(IMPORT_OT_uasset_material)
    bpy.utils.register_class(EXPORT_OT_uasset)
    bpy.types.TOPBAR_MT_file_import.append(menu_func)
    bpy.types.TOPBAR_MT_file_export.append(menu_func_export)


def unregister():
    bpy.types.TOPBAR_MT_file_export.remove(menu_func_export)
    bpy.types.TOPBAR_MT_file_import.remove(menu_func)
    bpy.utils.unregister_class(EXPORT_OT_uasset)
    bpy.utils.unregister_class(IMPORT_OT_uasset_material)
    bpy.utils.unregister_class(IMPORT_OT_uasset_texture)
    bpy.utils.unregister_class(IMPORT_OT_uasset)
    bpy.utils.unregister_class(UASSET_AddonPreferences)


if __name__ == "__main__":
    register()

# Life is Strange Remastered (UE 4.23) – format notes from the four sample files

Samples: `CH_S_Max01` (SkeletalMesh), `MI_Max01_Eye` (MaterialInstanceConstant),
`MM_Eye` (Material), `T_Max01_Eye` (Texture2D, DXT1). Everything below was checked against these files.

## Package container
- **Single merged files**: no `.uexp`/`.ubulk`; export `SerialOffset` is an absolute file offset.
  Texture bulk payload is appended after the last export, followed by the 4-byte tag `C1 83 2A 9E`.
- Header: legacy version `-7`, **UE4 version field = 0 (unversioned)** -> treat as 517 (4.23).
  Package flags = `0x80000000` only (FilterEditorOnly); **properties are still tagged** (no .usmap needed).
- Imports are 28 bytes, exports 104 bytes; name entries carry 4 trailing hash bytes.

## CH_S_Max01 – SkeletalMesh (export 51, 6.3 MB; 50 MorphTarget exports, 6 sockets)
Tagged properties (Skeleton, LODInfo, MorphTargets, Sockets...) end at `None`, then:

| Field | Size / layout |
|---|---|
| object-GUID flag | int32 (0) |
| FStripDataFlags | 2 bytes (`01 00`) |
| bounds | 7 x float (origin, extent, radius) |
| Materials | int32 count, then **40-byte** entries: `int32 ref, FName slot, int32 0, int32 bInit(1), int32 bOverride(0), float uvDensity[4]` |
| RefSkeleton | int32 N; N x (FName, int32 parent); int32 N; N x FTransform (quat xyzw, loc, scale = 40 B); int32 M; M x (FName, int32) name map |
| bCooked | int32 = 1 |
| NumLODs | int32 |
| LOD0 | FStripDataFlags(2), int32 numSections, sections..., index container, ActiveBoneIndices, RequiredBones, vertex buffers |

**Section** (verified chain over 11 sections):
`strip(2) matIndex(int16) firstIndex(i32) numTris(i32) bRecomputeTangent(i32) bCastShadow(i32) baseVertex(u32)
clothMappingCount(i32, 0) boneMapCount(i32) boneMap(u16[]) numVerts(i32) maxInfluences(i32)
clothAssetIdx(int16) clothGuid(16) clothLod(i32)
dupCount(i32) dupIndices(u32[]) nPairs(i32 == numVerts) extra(i32) pairs(8 B x nPairs)`

**Index container**: `uint8 dataTypeSize`, then bulk array `int32 elemSize, int32 count, data` (uint16 here).
**After indices**: `int32 n + uint16[n]` twice (ActiveBoneIndices, RequiredBones).

**Vertex buffers** (LOD0 = 44,700 verts):
1. Position: `Stride(12) N 12 N` + N x float3
2. Tangents/UV: `strip(2) numTexCoords N bFullPrecisionUV bHighPrecisionTangent`, tangent bulk (8 B/vertex),
   UV bulk (half2 per set). **Tangent bytes are signed int8 (/127)**: bytes 0-2 = tangent X, 4-6 = normal Z, w = +-127.
3. Skin weights: `strip(2) bExtraInfluences(i32) N` + bulk (16 B/vertex): `u8 bone[8], u8 weight[8]`
   (bone indices are **section-local**, translate through the section's boneMap; weights sum to 255).

## Coordinates
UE is left-handed Z-up (cm). Blender conversion: **mirror Y, keep winding** (99.8% of faces agree with
the vertex normals; flipping winding as well inverts the mesh). Bone matrices: `C @ M @ C` with `C = diag(1,-1,1,1)`.

## MI_Max01_Eye / MM_Eye
- MIC export: tagged props only up to ~6 KB (Parent, TextureParameterValues, ScalarParameterValues,
  VectorParameterValues, BasePropertyOverrides, ...); the remaining ~290 KB is a serialized shader/permutation resource.
  `ParameterInfo` is a tagged struct `{Name, Association, Index}`; texture values are import indices.
- MM_Eye keeps its full expression graph (48 exports): parameter defaults (textures, scalars, vectors)
  can be read from `MaterialExpressionTextureSampleParameter2D` / `ScalarParameter` / `VectorParameter` exports.
- Character-specific textures live under `/Game/Char/...`; shared defaults under `/Game/SirenBaseMaterials/DefaultTextures/`.

## T_Max01_Eye – Texture2D
After tagged props: guid flag(4), 2 x FStripDataFlags(4), bCooked(4), pixel-format FName(8), skipOffset(i64),
SizeX, SizeY, packedData, pixel-format FString, firstMip, numMips, then per mip:
`bCooked, bulkFlags, elemCount, sizeOnDisk, offset(i64)` [+ inline payload if flag 0x40] `, sizeX, sizeY, sizeZ`.
Mips 0-2 use flags `0x401` (payload in the appended bulk region at the given offsets); mips 3-9 are inline (`0x48`).
512x512 PF_DXT1 -> 131,072 B for mip 0; decoded output matches PIL's DXT1 decoder to within 1/255.

---
# Addendum: Skeleton and two more textures

## CH_M_Joyce01B_Skeleton – Skeleton (export 2, 533 KB, plus 1 SkeletalMeshSocket)
Tagged props: `BoneTree` (one entry per bone: `TranslationRetargetingMode`), `Sockets`, `SlotGroups`.
Native data after the `None` terminator:

| Field | Layout |
|---|---|
| object-GUID flag | int32 (0) |
| RefSkeleton | **same layout as in SkeletalMesh** (350 bones, 1 root `Reference`, no duplicate names) |
| AnimRetargetSources | int32 count (35), then per entry: `FName key, FName poseName, int32 n, n x FTransform(40 B)`; no mesh ref in cooked data. Every entry has 350 transforms; keys are character mesh names (`CH_S_Max01`, ...) |
| Guid | 16 bytes |
| SmartNames | TMap with one key, `AnimationCurves` (curve-name UIDs/metadata; not needed for meshes) |

Relation to the mesh: the 149 bones of `CH_S_Max01` are all present in this shared skeleton, with identical parents
(0 mismatches), but in a **different index order**, so mesh-bone <-> skeleton-bone mapping must be done by name.
Rest poses match except 6 bones (max local translation difference 0.17 cm).

## T_Max01_Eye_1
Byte-identical duplicate of `T_Max01_Eye` (same MD5).

## TX_DefaultEye_Sclera_BC – Texture2D, 2048x2048 PF_DXT1, 12 mips
Same layout as `T_Max01_Eye`. Mips 0-4 (flags `0x401`, 2,097,152 / 524,288 / 131,072 / 32,768 / 8,192 B)
sit back-to-back in the appended bulk region (offsets 0, 2097152, 2621440, 2752512, 2785280; total 2,793,472 B, exactly
the bytes between the last export and the closing `C1 83 2A 9E` tag); mips 5-11 are inline (`0x48`).
Decodes with the importer's BC1 path and matches PIL's reference decoder.

## Importer: Skeleton asset option
`Use Full Skeleton Asset` (default on) resolves the mesh's `Skeleton` property to its package, parses the shared
350-bone reference skeleton, and builds the armature from it. Bones present in the mesh keep the **mesh** rest pose
(the geometry is bound to it); the remaining bones use the Skeleton asset's reference pose. Matching is by bone name.
Verified: all 149 mesh bones keep identical world positions (0.000000 cm difference). Vertex groups are still named
from the mesh's bones. If the Skeleton asset is missing, the importer falls back to the mesh's own bones.

---
# Addendum: the game's eye shader (MM_Eye / MSM_Eye)

## What the cooked material still contains
`MM_Eye` is a `Material` export plus 47 expression exports: parameter nodes (scalar / vector / static switch /
texture-sample-parameter) and function calls. `FExpressionInput` is stored as 40 raw bytes
(`OutputIndex, InputName, Mask x5, ExpressionName`, then `bUseConstant` + constant for Scalar/Color inputs).
**The connecting math nodes are stripped at cook time**: of the 13 connected inputs, 9 point at nodes that are not in
the file (`Multiply`, `LinearInterpolate` x3, `Reroute` x2, `Constant3Vector`, `Normalize`, and a
**`MaterialExpressionCustom`** HLSL node). The material's `Specular` / `EmissiveColor` outputs point at `Reroute` nodes
that are also gone. The real graph therefore cannot be reconstructed from the files; only parameters and defaults survive
(plus the actual compiled shader, which is not portable).

## How the importer approximates it
`build_eye_material()` is used when the resolved shading model is `MSM_Eye` or the material has an
`Iris Base Color Map` parameter. Parameters come from `MI_*` overrides, falling back to `MM_Eye` defaults.
- Both eyes use a planar UV centred on (0.5, 0.5) (eyeball radius ~0.365). The sclera map has a clear hole of
  radius ~0.15 in the middle, which matches `Iris Radius` (0.16), so the iris map (a full-frame disc) is scaled about
  the centre by `1 / (2 * Iris Radius * Iris Scale)`.
- `Pupil Scale` warps the iris sample radially (authored pupil assumed 0.7); `Iris Brightness`, a limbus darkening ring
  (`Limbus Falloff`, `Limbus Scale`; approximation), `Iris/Sclera Roughness`, `Specularity`.
- Sclera: map sampled 1:1, `Veins Weight` blends flat colour -> texture, tinted by `Sclera Color` and `Sclera Brightness`,
  eye-socket shadow from `Sclera Shadow Color/Radius/Hardness`.
- Wet normal map (`TX_DefaultEye_Wet_N`, BC5) tiled by `Normal UV Scale`, strength = 1 - `Flatten Normal`.
- Every parameter is a labelled Value/RGB node, so it can be tweaked in the Shader Editor.
- **Not reproduced:** the secondary environment cubemap highlights (`TX_FX_EyeHighlights_SixPoint_ENV`, `Iris Env. Weight`),
  eye redness (`Eye Redness *`), the refraction function `MF_EyeRefraction`, subsurface profile `SSP_Default_Eye`.

---
# Addendum: the nine `MI_Max01_*` material instances

All are `MaterialInstanceConstant` exports (one export each, ~230-560 KB, of which only 0.2-15 KB is tagged properties;
the rest is the serialized shader permutation). Properties read: `Parent`, `BasePropertyOverrides`
(`ShadingModel`, `TwoSided`), `TextureParameterValues`, `ScalarParameterValues`, `VectorParameterValues`,
`StaticParameters.StaticSwitchParameters` (`{ParameterInfo, Value, bOverride}`), `SubsurfaceProfile`.

| Instance | Parent | Shading model | Notes |
|---|---|---|---|
| Body, Pants, Bag_Parent | `MM_CharacterBody` | `MSM_Cloth`, two-sided | Base Color / Mask / Normal textures; Metallic, Roughness, Occlusion, Normal "Power" scalars |
| Bag_Inst | `MI_Max01_Bag_Parent` (an instance) | `MSM_Cloth` | overrides nothing but the base properties; resolved through the parent chain |
| Skin | `MM_Skin` | `MSM_PreintegratedSkin` | Base Color, Normal, Spec/Rough/SS Mask, Fresnel Mask; Skin Color Tint; texture-adjust switch on |
| Teeth | `MM_Skin` | `MSM_PreintegratedSkin` | AO map on, normal map **off**, Base Color Saturation = 0 |
| Head | `MM_SkinWithWrinkles_Hero` | `MSM_PreintegratedSkin` | as Skin plus AO, wrinkle masks/normals (22 `*_NM` blend weights, all 0), flush (weight 0), tears (weight 0) |
| Hair | `MM_Hair` | `MSM_Hair` | base map plus four strand-map slots that all use the shared `TX_DefaultHair_Strand_M`; roughness 0.35-0.5 |
| Eye | `MM_Eye` | `MSM_Eye` | see the previous addendum |

Static switches decide which texture/function is used (`Use Metallic Map`, `Use Normal Map`, `Use AO Map`,
`Enable Texture Adj. on BC`, ...). MI overrides win; otherwise the parent's `DefaultValue` is used if the `MM_*` file
is present, else the importer assumes the map is used.

## What the importer does (all verified numerically in Blender 5.3 with stand-in textures)
- **Cloth:** Base Color x Occlusion^`Occlusion Power`; Metallic = Mask.R^`Metallic Power`; Roughness = Mask.G^`Roughness Power`;
  Normal Texture with strength `Normal Power`; a soft sheen stands in for `MSM_Cloth`. Two-sided honoured.
- **Skin / Head / Teeth:** Base Color x `Skin Color Tint` (x AO map when `Use AO Map`; brightness/saturation when
  `Enable Texture Adj. on BC`); Specular = Mask.R, Roughness = Mask.G, Subsurface = Mask.B x `SSValue` x 0.1;
  Normal from `Normal Texture` / `Base Normal Map`; blush applied only if `Flush Weight` > 0.
- **Hair:** Base Color; opacity = base-map alpha cut at `OpacityMaskClipValue` (0.3333); Roughness = mean of min/max.
- Normal maps get the DirectX -> OpenGL green flip (operator option `Flip Normal Green`, default on).
- Texture colour space now follows the texture asset (`SRGB=False`, `TC_Normalmap`, `TC_Masks` -> Non-Color).

## Assumptions that could not be verified (the texture files and `MM_*` parents were not supplied)
1. **Channel packing.** `Mask Texture` = R metallic / G roughness / B occlusion and `Spec/Rough/SS Mask Map` =
   R specular / G roughness / B subsurface, taken from the parameter and switch names. The channels are explicit
   nodes, so they are easy to rewire if a texture turns out to be packed differently.
2. `Base Color Saturation` is treated as a multiplier (0 = grey); the subsurface strength (0.1) is an arbitrary scale.
3. The hair blend mode lives in `MM_Hair`; masked opacity from the base-map alpha is assumed.
4. Not reproduced: Fresnel "lighter" tint (all its parameters are 1.0 here, i.e. no effect), wrinkle blending,
   tears, the hair strand maps / scatter / second specular, subsurface profiles.

## Addendum: parent materials (MM_*) and MI_Generic_Eyeglass

**Correction to the previous addendum, item 3:** `MM_Hair` is **BLEND_Opaque** (no `BlendMode` property is serialized,
because it equals the default). Hair is therefore imported opaque, with no alpha cut-out.

What survives cooking in a `Material` export: parameter nodes (Scalar/Vector/Texture/StaticSwitch), texture samples,
`BlendMode`, `TwoSided`, `OpacityMaskClipValue` and `ShadingModel`. Multiply/Lerp/Reroute/Custom nodes and the
BaseColor/Roughness/Opacity input connections are stripped, so the real shader graph cannot be recovered; the
builders approximate it from the parameters. `BlendMode` and `TwoSided` are written only when they differ from
Opaque/False. The importer reads these from the parent chain, with instance overrides on top, and sets Blender backface
culling to `not TwoSided`.

| Material | Blend | Two-sided | Importer approximation |
|---|---|---|---|
| MM_Hair | Opaque | no | base map or Root-to-Tip tint gradient (UV V), desaturation, roughness from the mask map or the mean of Min/Max, specular = clamp(Specular Weight), clearcoat = min(SecondSpecWeight x 0.25, 1) with Second Specular Roughness, anisotropy 0.6 |
| MM_Eyelash | Masked | yes | `Base Color Map` is a BCA texture: colour x `Base Color Tint`, alpha x `Opacity Scale` |
| MM_EyeShadow | Translucent | no | single `DiffuseTexture`; its alpha is assumed to be the opacity |
| MM_Translucent_Eyeglass (via MI_Generic_Eyeglass) | Additive | n/a | transparent plus additive emission (texture x tint) plus a faint fresnel reflection driven by `Spec Fresnel Exp/Gain`. The parent material was not supplied, so this follows the instance parameters only |
| MM_SkinWithWrinkles_Hero_AltDiffuse | Opaque | no | skin builder, with `DiffuseMap_Selector` blending the base, specular/roughness and normal maps against the `*_Alternate` maps |

Verification: numeric probes on flat planes with synthetic textures cover the lash and shadow colour and alpha, the
hair values, the culling flags, the glass transparency and the AltDiffuse mix. All pass in Blender 5.3. Blender 2.93
was not run directly.

Unverified assumptions: `_M` channel packing, the subsurface 0.1 scale, the glass fresnel x0.1 scale, the clearcoat
x0.25 scale, eyeshadow alpha = opacity, hair Root-to-Tip direction along V, Saturation as a multiplier, and the
green-channel flip for normal maps. No real `_BC/_M/_N` textures were available to test against.

## Addendum: bone names are case-insensitive (Chloe rigging bug)

UE bone names are FNames, which compare **case-insensitively**. `CH_M_Chloe01` names two bones `LeftForeArm` and
`LeftForeArmRoll`, while the shared skeleton asset `CH_M_Joyce01B_Skeleton` calls them `LeftForearm` and
`LeftForearmRoll`. The old merge matched names case-sensitively, so those two mesh bones were treated as missing: their
vertex groups pointed at no bone, and the left forearm was left unskinned (edges stretched up to 84x when posing).

Fix: `merge_skeletons` matches by lower-cased name, returns `mesh_to_rig` so that vertex groups take the rig's names,
and appends any mesh bone the asset genuinely lacks under its mesh parent rather than dropping it. Texture-parameter
lookups are case-insensitive too.

Verified on Chloe (40,318 vertices, 182 mesh bones, 10 sections, 350-bone Joyce skeleton): every vertex group has a
bone, and posing LeftArm/LeftForearm no longer stretches the mesh. Chloe also contains 60+ face MorphTargets, which
are not imported.

Skeleton assets that parse correctly (valid hierarchy, one root each): Joyce01B 350 bones, Dog01 34, Doe 34,
Squirrel01 28, SeaGull01 20, Birds 17, Butterfly01 8. No creature meshes were supplied, so their skinning is untested.

## Addendum: eye parameters in Material Properties

The eye shader's Pupil Scale, Iris Radius, Iris Scale and Iris Brightness are Value nodes inside the node tree, so they
do not appear in the Material panel. They are now also exposed as material **Custom Properties** (Material tab >
Custom Properties) and drive the nodes. 1.0 is the neutral Pupil Scale (the pupil exactly as drawn in the iris texture, about 0.45 of the iris
width); lower shrinks it, higher dilates it. Tested on a flat plane: pupil radius follows the property.

Calibration note: an earlier build assumed 0.7 was neutral, which left Max's pupil (MI value 0.72) at the texture's
full size, clearly larger than in the game. Pupil radius now scales with the value (neutral 1.0). Against in-game
screenshots this gives a pupil/iris ratio of about 0.37 at 0.72 versus roughly 0.3 estimated in game; the exact game
formula is in the stripped material and is not recoverable, so this is a calibrated approximation.

## Addendum: texture wrapping (streaked sleeves, smeared hair)

Image Texture nodes were created with extension `EXTEND` (clamp to edge). Unreal textures wrap by default and the game
meshes tile their UVs far outside 0-1 (Max's hair cards span U = -1 .. 4.7; Chloe's vest reaches U = 1.29; knit cloth
tiles through `MF_TileUVs_WithUI`). Clamping smeared the edge pixels into long streaks. Nodes now use `REPEAT`; only the
planar eye maps (iris, sclera, wet normal) keep `EXTEND`.

Not reproduced: the hair material's strand maps (`Strand Map*`, tiled by the `Tile Strand UVs*` parameters, defaults 1-4)
and the cloth tiling function's parameters, so fine strand and weave detail from the game's shader is absent.
All textures sample UV channel 0 (`TextureStreamingData.UVChannelIndex`), and the meshes carry a single UV set.

## Addendum: pupil calibration against the real iris textures

Measured on the decoded iris textures (512x512, iris fills the frame; pupil edge = half-way point of the radial
luma profile): baked pupil / iris radius = Max 0.50, Chloe 0.50 (`T_Chloe01_Eye`, also used by Joyce), Kate 0.36.
Pupil Scale in the instances: Max 0.72, Kate 0.90, Joyce 0.80, Chloe 0.68. The shader's pupil radius = baked pupil x
Pupil Scale, giving 0.36 / 0.31 / 0.34 (Max / Kate / Chloe) when rendered through the add-on, consistent with the
0.25-0.35 measured on in-game screenshots. Kate's higher Pupil Scale is offset by her smaller baked pupil.
Parameters still not modelled: Iris Depth (Kate/Joyce 1.2, Max/Chloe 0.9), Iris Caustics (21.8 / 0.2-1.0),
Iris/Sclera Env. Weight and the environment map.

## Addendum: more eye instances (David, Warren, Frank, Victoria)

All four are `MM_Eye` instances and load through the existing eye shader unchanged (the importer reads every value from
the instance, so no per-character data is stored in the add-on).

| | David | Warren | Frank | Victoria |
|---|---|---|---|---|
| Pupil Scale | 0.75 | 0.80 | 0.73 | 1.00 |
| Iris Radius | 0.160 | 0.165 | 0.150 | 0.185 |
| Iris Brightness | 0.30 | 0.30 | 0.15 | 0.737 |
| Sclera Brightness | 0.65 | 0.50 | 0.45 | 0.70 |
| Iris Depth / Caustics | 1.2 / 0.277 | 1.2 / 21.78 | 1.2 / 0.277 | 1.2 / 21.78 |
| Iris texture | T_David01_Eye | T_David01_Eye | T_David01_Eye | T_Kate01_Eye |

David, Warren and Frank share one iris texture (not supplied, so its baked pupil is unmeasured); Victoria shares Kate's.

`T_David01_Eye` (shared by David, Warren and Frank): baked pupil 0.50 of the iris, mean iris colour about (123, 83, 55),
i.e. brown. Rendered through the add-on, pupil/iris = David 0.38, Warren 0.41, Frank 0.37, Victoria (Kate's texture,
Pupil Scale 1.0) 0.35. No in-game screenshots of these four were available to compare against.

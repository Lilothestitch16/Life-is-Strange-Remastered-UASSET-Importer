# Life is Strange Remastered (UE 4.23) – format notes

The first sections were written from four sample files: `CH_S_Max01` (SkeletalMesh), `MI_Max01_Eye`
(MaterialInstanceConstant), `MM_Eye` (Material) and `T_Max01_Eye` (Texture2D, DXT1). Later addenda come from further
characters, levels and the game's engine textures, and say what they were checked against. Items that are fits to
screenshots rather than decoded from the files are marked as such ("calibration", "fitted by eye").

**Index of the later material work:** eyes (pupil calibration, catchlights) · hair (`MM_Hair`, engine strand map, colour
calibration) · EP1 NPC materials (`MT_M_*`) · eye-shadow slots · blank mask placeholder · unpainted atlas texels ·
colour textures whose alpha is not opacity · `MM_PaintSplat_*` · standalone texture / material import · **shader maps and decompiled
shaders (last two sections)**.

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
- `Pupil Scale` warps the iris sample radially, `Iris Brightness` and the limbus darkening ring are applied as in the shader (exact; see "MM_Eye exactly" at the end of this file), `Iris/Sclera Roughness`, `Specularity`.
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
2. `Base Color Saturation` on skin materials is a desaturation amount (0 = colour untouched; MI_MaxBra01_Skin sets 0 and is coloured in game); the subsurface strength (0.1) is an arbitrary scale.
3. The hair blend mode lives in `MM_Hair`; masked opacity from the base-map alpha is assumed.
4. Not reproduced: Fresnel "lighter" tint (all its parameters are 1.0 here, i.e. no effect), wrinkle blending,
   tears, the hair strand maps / scatter / second specular, subsurface profiles.

## Addendum: parent materials (MM_*) and MI_Generic_Eyeglass

**Correction to the previous addendum, item 3:** `MM_Hair` is **BLEND_Opaque** (no `BlendMode` property is serialized,
because it equals the default). Hair is therefore imported opaque, with no alpha cut-out.

What survives cooking in a `Material` export: parameter nodes (Scalar/Vector/Texture/StaticSwitch), texture samples,
`BlendMode`, `TwoSided`, `OpacityMaskClipValue` and `ShadingModel`. Multiply/Lerp/Reroute/Custom nodes and the
BaseColor/Roughness/Opacity input connections are stripped, so the *node graph* cannot be recovered; the compiled
shaders can (see "Shader maps inside Material exports" at the end), and the builders approximate the graph from the parameters. `BlendMode` and `TwoSided` are written only when they differ from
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
formula is not in the node graph, so this is a calibrated approximation (the compiled shader, see the last sections, contains it).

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

## Addendum: levels (.umap) and BuiltData

**Layout.** A cooked `.umap` is the same single-file package format (legacy -7, unversioned). Exports: `World`, `Level`
(PersistentLevel), `WorldSettings`, and for every actor an `<Class>` export plus its components. Tagged properties work
as in assets. Links are 1-based FPackageIndex values: an actor's `RootComponent` and a component's `AttachParent` point
at export `index-1`; a component's export `outer` is its actor. Mesh components reference their asset through an import
(`StaticMesh` / `SkeletalMesh`), resolved to a `/Game/...` package path and loaded from the Content folder.

**Transforms.** `RelativeLocation` (cm), `RelativeRotation` (FRotator: pitch, yaw, roll in degrees) and
`RelativeScale3D`, all omitted when default. Rotation uses `FRotator::Quaternion`; world = parent x local, with an
un-parented non-root component hanging off the actor's root. UE to Blender is the same Y mirror as the meshes:
`M @ T @ M`, translation x 0.01. Verified: a light with pitch -12 / yaw 13.76 points along (0.9501, 0.2327, -0.2079)
in UE and (0.9501, -0.2327, -0.2079) in Blender. UE lights shine along +X, Blender lights along -Z, so lamps get an extra
-90 degree Y rotation; scale is dropped for lights.

**What is imported.**
| UE component | Blender |
|---|---|
| StaticMeshComponent / SkeletalMeshComponent | the mesh asset (same importer, shared mesh data for repeats), placed at the component transform; if the asset is not under the Content folder an empty with `missing_mesh` is placed |
| Directional / Point / Spot / Rect light | Sun / Point / Spot / Area light; `LightColor` (FColor, sRGB) to linear; `CastShadows`, `SourceRadius`, `LightSourceAngle`, cone angles |
| SkyLightComponent | world background colour (option); empty with the UE values |
| ExponentialHeightFog / AtmosphericFog | empty with `ue_` custom properties (density, colour, ...) |
| BrushComponent (volumes) | wire box from the BSP `Model` bounds x component scale, in a hidden "Volumes" collection; PostProcessVolume `Settings` stored as JSON in `ue_Settings` |
| Decal / Audio / ReflectionCapture | empty |

Cooked BSP `Model` exports have no tagged properties; after the `None` terminator the bounds are an
`FBoxSphereBounds` (origin, half-extent, radius) found by scanning for a radius equal to the extent length.

**Light units are approximate.** Unreal exposure is automatic, so there is no exact mapping. Sun strength =
Intensity x 0.3, point/spot watts = Intensity x 0.02 (both times the "Light Strength" option); UE defaults used when
`Intensity` is not serialized (sun 10, point/spot 5000). `AttenuationRadius` is stored but not applied.

**Not handled.** Instanced / foliage mesh components keep their per-instance transforms in a native array that is not
read, so only the component origin is placed (with a warning). Level Blueprint logic, sublevel streaming and
landscape are not imported. Static-mesh placement was verified with a skeletal mesh and with a missing asset; no
StaticMesh asset was available to test the shared-data path against real data.

**BuiltData.** `<Map>_BuiltData.uasset` holds a single 71 MB `MapBuildDataRegistry` plus a `LightMapTexture2D` and a
`ShadowMapTexture2D`: baked lighting only (lightmaps, shadow maps, probes). Blender has no equivalent, so the importer
detects the package and declines with a message pointing to the .umap.

Tested on `WhatIf_Menu_E1_AMB.umap` (an ambience sub-level: 2 directional lights, 1 point light, sky light, 2 fog
actors, post-process volume, 2 brush volumes, 9 placeable components; no meshes).

## Addendum: instanced / foliage meshes, streaming, reflection captures (E1_1A maps)

- **Instanced components** (`InstancedStaticMeshComponent`, `HierarchicalInstancedStaticMeshComponent`, foliage): the per-instance transforms are *not* tagged properties. After the tagged properties of the component export there is a bulk array: `int32 elementSize` (64, sometimes 80) then `int32 count`, followed by `count` row-major FMatrix (row-vector convention, translation in row 3). Transpose to get a column matrix, then multiply by the component matrix. E1_1A.umap holds 16 such components / 6018 instances.
- Importer: each instance becomes an object sharing one mesh datablock (collection `Instances`; original hidden). If the mesh asset is missing, a vertex cloud `<name>_instances` (one vertex per instance, custom props `missing_mesh`, `instance_count`) is created. The add-on option **Max instances** (default 5000 per component) caps the count.
- **Soft references** (`SoftObjectProperty`, e.g. `LevelStreaming.WorldAsset`): FName (asset path) + FString (sub-path). Used to list the streamed sublevels (E1_1A streams E1_1A_AMB, _BWF, _BackgroundC, _CliffFuture_GR2/GRC/LD, _FX, _FXC, _SD); the importer only reports them – import each .umap separately.
- **Reflection captures**: shown as spheres sized by `InfluenceRadius`.
- `*_BuiltData.uasset` (MapBuildDataRegistry) is baked lighting only and is declined by the importer.

## Addendum: outfit-variant meshes (CH_S_MaxBra01)
Variant meshes reference their own material instances (`MI_MaxBra01_Body/Head/Skin`, plus the shared `MI_Max01_Eye/Hair/Teeth`). If the variant MI file isn't in the Content folder, the importer now retries without the outfit token (Bra/Underwear/Towel/Pajamas) – `MI_Max01_Body` etc. – and reports the substitution. The variant's own textures (e.g. a bra-specific body map) can only appear if the real `MI_MaxBra01_*` files and their textures are provided.

Asset lookup fallback: if an asset isn't at its exact game path, the importer matches the file name (case-insensitive) anywhere under the Content folder / the mesh's folder, so misfiled textures (e.g. `T_MaxBra01_*` placed in `Tex/Max01`) are still found.

## Addendum: texture export
`decode_texture_package(..., with_raw=True)` also returns the pixel-format string and the raw top-mip payload. PNG (zlib + CRC chunks) and TGA (type 2, 32 bpp, top-left) are written in pure Python; DDS uses the legacy header with FourCC `DXT1/DXT3/DXT5/ATI2` (BC5) so the original blocks are copied verbatim, otherwise an A8R8G8B8 bitmask header.

## Addendum: CH_NPC_Void (unlit emissive-only material)
`/Game/Packages/Characters/EP1/CH_Shaders/Materials/CH_NPC_Void` is a base `Material`: `MSM_Unlit`, `BLEND_Masked`, only `EmissiveColor` connected (to a `Constant3Vector`), no OpacityMask, no textures. The constant is stripped from the cooked file; black unlit looked wrong on the Max DarkRoom bag, so the importer builds it as a fully transparent (void) surface. Used by `CH_S_MaxDarkRoom01` on the bag/strap and a second small slot.

`CH_S_MaxDarkRoom01` slot 1 (`CH_NPC_Void`) is the bag + strap geometry: its UVs (0..1) fit `T_Max01_Bag_BC/M/N` exactly. The game swaps the blank-out material at runtime, so the importer's **Bag On Void Slot** option substitutes `MI_<Char>_Bag_Inst` (found via the sibling `MI_<Char>_*` names) on the first void slot; later void slots stay transparent. `T_Max01_Bag_WetMask` is a rain/wetness parameter texture and isn't used.

## Addendum: hair look (MM_Hair)
Hair was too glossy/orange next to in-game: second-specular → coat now `Second Specular Weight × 0.08` (was 0.25), anisotropy 0.3 (was 0.6), and the missing `Strand Map` streaks are approximated with a noise texture stretched along V (160×Tile Strand UVs in U, 5 in V), modulating base colour by ±17 %. Colour itself comes from `T_Max01_Hair_BC`; calibration of tint against in-game screenshots still needs the real texture.
`T_Max01_Hair_BC` is a flat colour (2048², sRGB 84,51,24), so Max's in-game ash-brown (mid-tones ~135,110,80 – 160,130,100 sampled from screenshots) comes from the shader, not the texture. The importer adds a "Hair Scatter" Hue/Saturation node (linear space: saturation 1 − 0.28·ScatterWeight, value 1 + 1.35·ScatterWeight; Max ScatterWeight = 1.26) which probes at ≈(135,106,90) sRGB. Only Max's hair has been calibrated.
Hair base maps (2048², near-flat colours, sRGB mean): Max01 84,51,24 | Chloe01 10,100,194 | ChloeChild 190,115,57 | ChloeUnderwear01 49,100,142 | ChloeWheelChair 149,98,36 | Kate01 161,105,30. Because Chloe's blue already matches the game, the earlier multiplicative lift was replaced by an additive warm scatter term `0.075·min(ScatterWeight,1.3)²·(1.29,0.93,0.78)` (linear). Resulting base colours: Max (134,105,90), Chloe01 (35,104,194), Chloe02 (124,136,163), ChloeChild (191,117,63), Wheelchair (151,101,44), Kate (162,107,39). Only Max is checked against a screenshot; Chloe02 (weight 3.1) may look too washed.
Correction: matching lit in-game screenshots as if they were albedo made the hair far too bright in Blender (viewport lighting adds its own). The scatter term is now a small albedo-level desaturation `0.0155·min(weight,1.3)²·(0.75,1.2,1.5)` (linear): Max → (92,70,61), Chloe01 (24,103,194), Chloe02 (67,112,151), ChloeChild (190,115,61), Wheelchair (150,99,41), Kate (161,106,36).
Hair-card UVs are isotropic (≈0.42 m per UV unit in both U and V; ~47 % of triangles have their long side along U), so a UV-aligned strand pattern runs the wrong way on many cards and, at the old 320 U-scale, was ~1 mm fine. The strand-streak approximation now uses Object-space coordinates (≈5 mm across, ≈10 cm along Z, i.e. 100×Tile Strand UVs per metre across).

## Addendum: hair, final model (MM_Hair)
Lit in-game Max hair is warm golden-brown with darker roots and lighter tips; the cooked base map is a single flat colour, so the earlier noise streaks and desaturating "scatter" term were removed. The importer now writes a per-vertex float attribute `ue_root_tip` (0 root … 1 tip, estimated from each hair vertex's distance to the middle of the head; correlates 0.81 with height on Max) and the hair material multiplies the base colour by 0.7 + 0.6·tip. Second-specular → coat weight is `weight × 0.04`, anisotropy 0.3, Specular Tint is warm (1, 0.82, 0.6). Material custom property `ue_hair` marks hair materials.

## MM_Hair reverse engineering (final)
MM_Hair uses MSM_Hair: pins are Metallic = scatter, Specular, Roughness, Normal = strand tangent. Tangent A = (0,1,0) and strands measured along the mesh V direction (96% of hair triangles, UV density ~0.42 m/unit on both axes). The importer therefore: feeds a UV Tangent node into Principled anisotropy (rotation 0.25 so the stretched highlight runs along V), maps Scatter Weight to a warm Sheen, keeps Roughness Min/Max, Specular Weight, Second Specular (as a faint coat) and Desat, and applies the per-vertex `ue_root_tip` root-to-tip ramp. Strand/flow/gradient maps (engine defaults) are not shipped with the game files, so their streak detail is not reproduced.

## MM_Hair, with the engine default textures (supersedes the root-to-tip notes above)
- `TX_Default_Flow` is a constant (0,1,0) -> flow along V; `Use Flow Map` is off anyway. `TX_ColorGradient_BC` is a 256x64 palette (8 rows of 8 px, x = root->tip) but `Use Root to Tip Mask` is False in every hair MI, so **no root-to-tip gradient exists in the game's shader**; the earlier `ue_root_tip` ramp was removed.
- `TX_DefaultHair_Strand_M` (512x512 DXT1, mean 0.43, tileable) is fine vertical streaks (variation along U, long along V). MM_Hair samples it separately for Specular, Roughness, Scatter, Second Specular, PDO and Tangents, each with `Tile Strand UVs (X)` and `Strand Power (X)`, gated by `Enable Strand Map for X`. Base colour = `Base Color Map` only.
- Importer: Roughness = lerp(Min, Max, 0.43*strand^power), Specular = Specular Weight * strand/0.43, Sheen (scatter) modulated the same way; anisotropy along V. A 256x256 copy of the strand map is embedded in the add-on and used when the game texture isn't found.

## Hair colour calibration
`Desat` is 0.01 on every hair MI, yet the game's hair is clearly less saturated than the Base Color Maps (child Chloe 190,115,57 -> muted brown in game). The importer adds an empirical "Hair Calibration" Hue/Saturation node (saturation x0.92 in Blender's linear HSV, value x0.88; ~x0.8 saturation as seen) and uses neutral specular/sheen tints (the earlier warm tints made light hair too orange). This is a visual fit, not a value read from the file. Edit the node to taste.

## EP1-era NPC materials (MT_M_*)
`MT_M_ChloeWheelChair01_Body/Head` are MaterialInstanceConstants of `Simple_CH_NPC_Body_Cubemap` / `Simple_CH_NPC_Head_Cubemap` (MSM_Cloth override). Textures: Diffusemap (_D), NormalMap+Roughness (_N), RoughnessMap (_R), SpecularColorMap (_S), `RGB Mask_unused_Emi_Skin` / `RGB Mask_unused_unused_Skin` (_RGB; channel names suggest B = skin, G = emissive on the body); scalar Specular Multiplier; head vector SSS Color. `build_legacy_npc_material` maps them (R of RoughnessMap -> roughness, S red x0.5 x multiplier -> specular, skin mask B -> subsurface weight 0.1 with SSS Color). Channel meanings are inferred from the names; the parent shader graph was not available.

## Eye-shadow slots pointing at the teeth material
CH_S_KateSuit01 lists the slot `MI_Kate01_EyeShadow` with the import `MI_Kate01_Teeth` (and the gums slot with it too), so the same instance was used twice and the eye-shadow geometry rendered with the teeth texture (black). The importer now treats a slot whose name contains "EyeShadow" as eye shadow: it uses `MI_<slot>` if present, else `/Game/SirenBaseMaterials/Character/MM_EyeShadow`.

## Blank mask placeholder
`MI_JoyceYounger01_Skin` uses `Spec/Rough/SS Mask Map = TX_Blank_MRO`, the engine's "no mask" texture. Read as a mask it gives zero specular/roughness (black mirror skin), so masks named *blank* are now ignored (defaults used).

## Unpainted atlas texels (Joyce skin)
`CH_M_JoyceYounger_Body_D` is a body atlas with a black unpainted background; the hand/finger UVs of the skin slot reach into it, giving black fingertips and finger pads. The skin builder now detects atlases with a large black fraction and fills texels with max(RGB) < ~0.01 with the mean painted skin colour ("Skin fill (unpainted texels)" node).

Atlas padding: the unpainted texels are now also dilated from the nearest painted texels (`_dilate_atlas`), because bilinear filtering otherwise drew dark seam lines along island edges (palm creases, wrist).

## Eye catchlights (Kate, Courtney)
`MI_Kate01_Eye` / `MI_Courtney01_Eye` use MM_Eye with `Env. Map = TX_FX_EyeHighlights_SixPoint_ENV` (a cube map) weighted by `Iris Env. Weight` / `Sclera Env. Weight` (Courtney 1.0, Kate 0.1; in game Courtney's eyes show strong catchlights, Kate's small ones). The cube map is not importable, so the eye shader mirrors two of its six spots in camera space (reflection vector from the mesh normal, thresholded dot products, emission scaled by `(Env Weight + 0.35) * 6`), plus a small iris self-illumination from `Iris Caustics`. The spot directions and sizes were fitted by eye to in-game screenshots, not read from the file. `MI_Kate01_Eye_E2_4C_CampusB_LD2` differs from `MI_Kate01_Eye` only by `Enable Eye Redness = True` / `Eye Redness Weight = 1.0`.

## Pupil Scale calibration (eyes) - SUPERSEDED by "MM_Eye exactly" at the end of this file
Pupil/iris ratios measured on in-game screenshots versus what "baked pupil x Pupil Scale" gives: the game pupil grows much faster with the instance value than linearly. Fitted lookup (instance value -> effective multiplier on the baked pupil): 0.70 -> 0.59 (Chloe 0.68, Max 0.72), 0.80 -> 0.95 (Joyce), 0.90 -> 1.20 (Kate, Courtney), 1.00 -> 1.30 (Victoria, game ratio ~0.45); linear in between, slope 1 outside. The raw instance value is kept as the material custom property "Pupil Scale (MI value)". This is a fit to six characters, not a decoded formula; Joyce's point rests on one screenshot of a dark iris.

## Colour textures whose alpha is not opacity (Victoria hair)
`T_Victoria01_Hair_BC` stores real colour in RGB but its alpha is 0 over most of the map; MM_Hair is opaque and
ignores it. Blender's Image Texture node multiplies colour by alpha for straight-alpha images, so the hair rendered
black. `_nimage` now sets `alpha_mode = 'CHANNEL_PACKED'` whenever the alpha output is not wired (colour-only use).
Nodes that do use alpha (eyelash BCA) are unchanged.

## MM_PaintSplat_* (Victoria, Dark Room)
`MI_Victoria01_Paint_Head` has parent `MM_PaintSplat_Head`, which was not mapped to any builder, so the face fell
through to a generic mapping and rendered black. It takes the same inputs as `MM_SkinWithWrinkles_Hero`, so it is
now built with the skin builder. The paint overlay (`AnimationProgress` with `AnimationProgressMap`, `PaintColor`)
is not reproduced; the instances are at progress 0, i.e. clean skin.

## Standalone texture and material import (operators)
`import_image.uasset_texture_ue423` decodes the first `Texture2D` export of each selected package with the same
decoder the materials use (DXT1/3/5, BC5, B8G8R8A8, G8) and creates an RGBA float image (rows flipped to Blender's
bottom-left origin). Colour space comes from the asset's own `SRGB` flag and `CompressionSettings`
(`TC_Normalmap`, `TC_Masks` or sRGB off -> Non-Color). *Keep Alpha* off sets `alpha_mode = CHANNEL_PACKED`.

`import_material.uasset_ue423` reads `Material` / `MaterialInstanceConstant` exports through `Ctx.material_params`
(parent chain resolved by game path, then by file name under the Content folder or the file's folder) and builds the
material with `build_material`, i.e. the same family dispatch as for meshes (`material_family`): eye, hair, skin,
cloth, eyelash, eye shadow, glass, unlit, legacy NPC. Missing parents fall back to switch defaults and are reported;
missing textures become placeholders and are reported.

## Max01 material instances, second pass (Bag_Parent, Head_NoMakeup, Pants, Skin_Dirty, Teeth ...)
All eleven `MI_Max01_*` files parse and build without errors (checked headless; textures not supplied, so only the
parameter wiring was exercised). None of the `MM_*` parents were supplied, so family detection comes from the instance's
own `ShadingModel` and parameter names.

| Instance | Parent chain | Shading model | Builder | Notes |
|---|---|---|---|---|
| `MI_Max01_Bag_Inst` | `MI_Max01_Bag_Parent` -> `MM_CharacterBody` | MSM_Cloth, two-sided | cloth | Bag_Inst only overrides the shading model / two-sided flags; every parameter and texture (`T_Max01_Bag_BC/_M/_N`) comes from Bag_Parent |
| `MI_Max01_Bag_Parent` | `MM_CharacterBody` | MSM_Cloth, two-sided | cloth | Same values as Bag_Inst |
| `MI_Max01_Body`, `_Pants` | `MM_CharacterBody` | MSM_Cloth, two-sided | cloth | Packed mask `T_Max01_*_M` (metal/rough/AO), normal `_N`; Pants has no `Roughness Power` override (default 1) |
| `MI_Max01_Hair` | `MM_Hair` | MSM_Hair | hair | Roughness strand tile 4 / power 4, specular tile 2 / power 1.5, scatter 1.26, second specular weight 2.0, shift 2.5; `Use Root to Tip Mask` absent (off) |
| `MI_Max01_Head` | `MM_SkinWithWrinkles_Hero` | MSM_PreintegratedSkin | skin | Tint (0.90, 0.81, 0.77), flush/tear parameters (Flush Weight 0, Tear Weight 0 = off), wrinkle maps WM1/WM2 |
| `MI_Max01_Head_NoMakeup` | same | same | skin | Same shader; uses the **`T_MaxBra01_Head_*`** maps (BC/N/AO/F/M), tint neutral white, no tear/flush overrides |
| `MI_Max01_Skin` | `MM_Skin` | MSM_PreintegratedSkin | skin | `T_Max01_Body_BC/_N/_M`, tint (1.0, 0.998, 0.883), Fresnel falloff power 2, `Enable Texture Adj. on BC` on |
| `MI_Max01_Skin_Dirty` | `MM_Skin` | same | skin | Same as Skin with **`T_Max01d_Dirty_Body_BC`** and `T_Max01d_Dirty_Skin_M` (body normal shared) |
| `MI_Max01_Teeth` | `MM_Skin` | same | skin | `T_Max_Teeth_BC`, default teeth AO/mask textures, normal map off, Fresnel falloff 1 |
| `MI_Max01_Eye` | `MM_Eye` | MSM_Eye | eye | Pupil Scale 0.72, Iris Radius 0.16, Env weights 0.3 / 0.12 (see the eye sections above) |

What "decompiling" gives here: the cooked `MM_*` materials lose their expression graph (Multiply / Lerp / Reroute / Custom
nodes are stripped), **but each Material export still contains the serialized shader map: zlib-compressed SM5 (DXBC)
bytecode for every permutation.** (An earlier version of this note said the compiled shaders were not in the files; that
was wrong.) They were extracted, disassembled and converted to readable GLSL: see `decompiled_shaders/README.md`. The
importer's materials are still parameter-driven reconstructions; the shaders are the reference to check them against.

## Hair formulas taken from the decompiled MM_Hair shader (applied)
Per channel the shader computes the strand factor `s = 1 - (1 - tex(uv * Tile))^Power` (not `tex / 0.43` raised to the power,
which the importer used before). Outputs: Roughness = `lerp(Roughness Min, Roughness Max, s)`; Specular = `clamp(s * Specular Weight, 0, 1)`
(unnormalised, so about 0.43x the previous value); the Metallic pin carries `clamp(s * Scatter Weight, 0, 1)` (mapped to sheen, mean
level unchanged); second specular weight is also multiplied by the specular strand. The tangent is `lerp(Tangent B, Tangent A, s_tangent)`
with `s_tangent` from `Strand Contrast (Tangents)`; MI values have A = B = (0,1,0) for Max and Victoria, so the fixed anisotropic direction is
kept. Not applied: pixel depth offset, the gradient-texture colour path (only used when `Use Base Color Map` is off), eye reflection terms.

## Shader maps inside Material exports (how the shaders were recovered)
Applies to the cooked `MM_*` parent materials (checked on MM_Hair, MM_Eye, MM_EyeShadow, MM_Eyelash, MM_Skin,
MM_SkinWithWrinkles_Hero (+ _AltDiffuse), MM_CharacterBody, MM_PaintSplat_Body/Hair/Head, MI_Generic_Eyeglass).

- The `Material` export is large (130-600 KB) because, after the tagged properties and expression list, it holds the serialized
  **FMaterialShaderMap**. It is a UE 4.23 *frozen memory image*: pointer-heavy, 8-byte aligned structures, not a plain property list.
- A string table lists the shader types, vertex factories and uniform-expression types present, each as `int32 length, ASCII
  (NUL-terminated), 4-byte hash` (`TBasePassPSFNoLightMapPolicy...`, `TGPUSkinVertexFactory`, `FMaterialUniformExpressionScalarParameter`,
  then the parameter names such as `Iris Radius`). Parameter names appear in **first-use order** per expression type, which is the
  order of the Material's parameters (vector, scalar, texture).
- Shader code is stored **zlib-compressed** (`78 9C`). Decompressing every stream and scanning for `DXBC` (container header; total size is the
  `uint32` at +24) yields **Shader Model 5 bytecode**: vertex, pixel, geometry and compute shaders for every permutation (lighting
  policy, vertex factory, depth / velocity / shadow passes). The distinct count per material is 34-115. Extracting is 30 lines of Python
  (`decompiled_shaders/extract.py`).
- Base-pass pixel shaders write the GBuffer: `SV_Target` (lit colour), `1` (world normal * 0.5 + 0.5, plus a per-object value),
  `2` (metallic, specular, roughness, shading-model id), `3` (base colour + AO/dither), `4`-`6` (custom data, velocity, static
  shadowing). MSM_Hair has one more output. Translucent materials (MM_EyeShadow, glass) have a single output.
- The material parameters live in a constant buffer (`cb2` or `cb3` depending on the permutation); `cb0` is the view, `cb1` the primitive.
  Scalars are packed four per float4 and **folded sub-expressions get their own slots**, so slot -> parameter-name is not recoverable
  from the name order alone; the uniform-expression set itself is in the frozen image and was not decoded. Texture `t#` order follows the
  `TextureParameter` order.
- Toolchain used: dxbc-spirv (`dxbc_disasm`, `dxbc_compiler`: DXBC -> SPIR-V) and SPIRV-Cross (SPIR-V -> GLSL 460,
  `--vulkan-semantics`), both built from source. Output names are SSA temporaries.
- Limits: the file carries all permutations of the *parent's* default static switches only. Static-switch instance overrides
  (`Use Base Color Map` etc.) select code paths that are not all present; e.g. MM_Hair's compiled default path takes its colour from a
  gradient lookup, whereas instances with `Use Base Color Map` on use the texture.

## Decompiled shader findings
**MM_Hair (read and applied).** Strand factor per channel: `s = 1 - (1 - tex(uv * Tile))^Power`. Roughness = `lerp(Min, Max, s)`;
Specular = `clamp(s * Specular Weight)`; Metallic pin = `clamp(s * Scatter Weight)`; second-specular weight = `s_spec * Second Specular Weight`;
tangent = `lerp(Tangent B, Tangent A, s_tangent)`; colour (default path) = gradient texture sampled at `(fract(-(1-t)^p), Color Gradient ID)`.
A pre-integrated LUT is sampled at `dot(N, L) * 0.5 + 0.5` for scatter; pixel depth offset moves depth from a strand map (`PDO Weight`,
`PDO Mask Strength`). The importer applies the strand, roughness, specular and scatter formulas (see the section above).

**MM_Eye (read, not applied).** Normal map UV = `uv / Normal UV Scale + 0.5 - offset`; the normal is blended toward (0, 0, 1) by `Flatten
Normal` and a smoothstep of radial distance with two limbus edges (about 0.035 and 0.045 plus the Limbus terms); the reflection vector is
bent by that normal, rotated about `Env. Rotation Axis` by `Env. Rotation` (sin/cos Rodrigues rotation) and used to sample the `Env. Map`
cube; the result is distance-faded (`1 - min(dist / 256, 1)`) and weighted by `Iris/Sclera Env. Weight`. Sclera colour is the texture
blended by `Veins Weight`, times `Sclera Color`. The add-on approximates the cube with two fixed highlight spots.

*Checked against the add-on (eye reflection steps):* the normal map is blended to (0, 0, 1) by `lerp(Flatten Normal, 1, iris mask)`, so it bends the reflection by at most 5 % (negligible); `Env. Rotation` has no value in `MM_Eye` and none of the instances seen (Chloe, Courtney, Joyce, Kate x2, Max, Victoria) overrides it, so the rotation is the identity; the sclera samples the cube along `normalize(R.x, R.y, R.z - 1)`-like direction, the iris along R itself; per-region weight is `lerp(Sclera Env. Weight, Iris Env. Weight, iris mask)`; the distance fade `1 - min(d / 256 cm, 1)` is already contained in the screenshot-fitted spot strengths. The cube was supplied afterwards and is now decoded and used (see the TextureCube section at the end).


**Not yet read:** MM_Skin, MM_SkinWithWrinkles_Hero(+AltDiffuse), MM_CharacterBody, MM_Eyelash, MM_EyeShadow, MM_PaintSplat_*,
MI_Generic_Eyeglass. They are decompiled in `decompiled_shaders/`.

## TX_FX_EyeHighlights_SixPoint_ENV (TextureCube) and the real eye catchlights (applied)
- Export class `TextureCube`, `PF_FloatRGBA` (half floats), `TC_HDR`, 64x64 per face, 7 mips; `FTexturePlatformData` is laid out as for a
  Texture2D, with `NumSlices = 6` in the header and the 6 faces stored back to back in each mip (+X, -X, +Y, -Y, +Z, -Z, D3D order). The
  importer decodes mip 0 (`decode_cube_package`).
- Face to direction (UE world: X forward, Y right, Z up; u, v in [-1, 1], v down): +X `(1, -v, -u)`, -X `(-1, -v, u)`, +Y `(u, 1, v)`,
  -Y `(u, -1, -v)`, +Z `(u, -v, 1)`, -Z `(-u, -v, -1)`.
- The cube is black except for **six soft spots** (about 2.5 degrees rms radius, grey): UE directions / peak values
  `(-0.256, -0.877, -0.408) 1.29`, `(-0.411, 0.414, 0.812) 1.21`, `(-0.752, 0.504, -0.425) 1.01`, `(0.992, -0.095, 0.080) 0.64`,
  `(0.434, 0.500, 0.749) 0.53`, `(-0.692, -0.673, 0.262) 0.47`. (Two faces hold two spots each.)
- It is sampled in **world space**, so the catchlights depend on the character's orientation. The importer resamples the cube to a
  1024x512 (512x256 inside materials) equirectangular float image laid out for Blender's Environment Texture node (Blender direction = UE
  with Y mirrored; `u = 0.5 - atan2(y, x) / 2pi`, `v = 0.5 + asin(z) / pi`; verified with a Cycles render of a sphere), samples it with the
  world-space mirror vector of the eye normal, rotates by `Env. Orientation X/Y/Z (deg)` then by the game's `Env. Rotation (deg)` about Z, and
  draws the result as emission with the weight `lerp(Sclera Env. Weight, Iris Env. Weight + 0.35 floor, iris mask)` x 6 / 1.2.
- **Default orientation** (-58.3, -14.67, 30.26 degrees XYZ Euler): solved from the two spot directions fitted to the Kate / Courtney close-ups
  (camera space (-0.34, 0.36, 0.87) and (0.32, -0.20, 0.92)); the cube's second and fifth spots (peaks 1.21 / 0.53, 50 degrees apart, ratio 0.44 -
  the same separation and weight ratio as the fit, which is why they were identified). On the Kate mesh the two fitted spots and cube spots 2 and 5 hit the
  same two cornea vertices, one per eye. The other four spots stay outside the cornea for a front view, but one lands next to the right eye's catchlight
  (peak 0.64) and could show on the sclera. Turning the head relative to the lighting moves the catchlights, as in the game.
- The material property `Env: Real Cube (0/1)` blends back to the old camera-space fit (0); without the cube file the old fit is used.
- The standalone Import Texture entry also converts a TextureCube into an equirectangular image.

## MM_Eye exactly: the uniform-expression set and the constant-buffer slot map (applied)
The Material export holds, in plain bytes just before the compressed shader code, a serialized `FUniformExpressionSet`. Each shader reads the material parameters
from a constant buffer filled from that set, so it is the missing link between the DXBC and the parameter names. The tree format (little-endian, no padding):

| tag (u64) | node | payload |
|---|---|---|
| `09` | ScalarParameter | `id` u64, `02 ff ff ff ff` (association / index), default f32 |
| `0c` | Constant | 4 x f32, ValueType u8 (`0f`) |
| `04` | FoldedMath | child A, child B, `op` u8 (0 add, 1 sub, 2 mul, 3 div, 4 dot), ValueType u32 |
| `13` | Max | child A, child B |
| `03`, `01`, ... | ComponentSwizzle / VectorParameter | vector side; only needed for the vec3 / vec4 parameters, not decoded further |

The tags and ids are 0-based indices into the shader-map name table (types and parameter names interleaved in first-use order, `decompiled_shaders/MM_Eye/parameter_order.txt`; tag `09` is simply where `ScalarParameter` sits in that table, so other materials use other numbers - `uniform_expressions.py` reads the table from the file); the scalar list is a flat array of such trees and the
constant buffer packs them four per float4 in list order, after the vector parameters. Reading the list from `NormalUVScale` onwards and checking each slot against
how the pixel shader uses it (e.g. `cb2._m19.z` is multiplied into the normal map as `Flatten Normal`) gives this map (member names as in the decompiled GLSL):

| member | x | y | z | w |
|---|---|---|---|---|
| `_m18` | (earlier slot) | Normal UV Scale | 0.5 / Normal UV Scale | Iris Scale |
| `_m19` | 0.5 / Iris Scale | **Iris Radius** | Flatten Normal | Iris Env. Weight |
| `_m20` | Sclera Env. Weight | Sclera Shadow Radius | max(Radius, 1e-5) | 1 / max(Radius, 1e-5) |
| `_m21` | Sclera Shadow Hardness | 1 - Hardness | max(1 - Hardness, 1e-5) | 1 / max(1 - Hardness, 1e-5) |
| `_m22` | Veins Weight | Sclera Brightness | Iris Radius x Iris Scale | that + 0.5 |
| `_m23` | Iris Depth | 2 x Iris Radius | **1 / (2 x Iris Radius)** | **Pupil Scale** |
| `_m24` | Iris Brightness | Limbus Scale | Limbus Falloff | Iris Specularity |
| `_m25` | Sclera Specularity | Iris Roughness | Sclera Roughness | subsurface profile id |
| `_m26` | Iris Caustics | AO Weight | | |

Vector members: `_m3` Env. Rotation Axis, `_m8` Sclera Shadow Color, `_m11` Sclera Color.

### What the pixel shader does with them
With `cs = (UV - 0.5) / Iris Scale` and `d = |cs|` (this is the `ScaleUVsByCenter` function: `UV/s + 0.5 - 0.5/s`):
- **Iris / sclera mask** `m = smoothstep(clamp((Iris Radius - d) / 0.035))`: a soft edge 0.035 UV wide just inside the iris radius (a second, 0.045 wide ramp
  with the same centre feeds the subsurface-opacity output only).
- **Pupil.** `p = clamp((1 - d / Iris Radius) * Pupil Scale)` (the raw instance value, no hidden factor) and the iris map is read at
  `0.5 + unit(cs) * 0.5 * (1 - p)`. The texture is stretched linearly from its own pupil edge out to the limbus and the middle texel fills the pupil, so
  **visible pupil / iris = 1 - (1 - baked) / Pupil Scale**, `baked` being the pupil radius drawn in the iris texture (relative to the iris radius). The
  earlier `Pupil Scale x Iris Radius / 0.155` fit was a coincidence of the six calibration characters; there is no Iris Radius term in K.
- **Limbus darkening** multiplies the iris by `1 - min(r_tex x Limbus Scale, 1) ^ Limbus Falloff`, `r_tex = 0.5 (1 - p)` being the radius read in the iris map
  (so it is 0 at the limbus where `r_tex = 0.5` and 1 inside the pupil), then by `Iris Brightness`.
- **Sclera colour** `lerp(1, map, Veins Weight) x Sclera Brightness x Sclera Color`; the map is read at `cs + 0.5` (so Iris Scale also scales the sclera map).
- **Eye-socket shadow** `s = clamp((1 - d / Shadow Radius) / (1 - Shadow Hardness))` and the **whole** colour (iris too) is multiplied by
  `lerp(Sclera Shadow Color, 1, s)`: full colour for `d <= Radius x Hardness`, down to the shadow colour at `d = Radius`.
- **Specular / roughness / env weight** are `lerp(sclera value, iris value, m)` of Specularity, Roughness and Env. Weight; the environment term is
  `max(weight x cube(rotated reflection) x distance fade + m5, 0)` added as emission, as already described in the cube section.
- **Iris Caustics** is written to the G-buffer metallic channel as `clamp(value, 0, 1)`, which the Eye shading model (shading model id 9) reads as `IrisMask`
  (iris normal lighting plus a caustic). Max 1.0 and Chloe 0.2 differ in the game; the add-on only approximates it with a small iris self-illumination.
- **Iris Depth** feeds a parallax / refraction offset of the iris UV (`MF_EyeRefraction`, the height map `TX_DefaultEye_MidPlane_D` read at the UV and at 0.5, the
  view vector refracted with eta 0.7487): a view-dependent shift of the iris; **not implemented** (the height map is not in the supplied files).
- `RefractionDepthBias`, `Eye Redness *` and `Enable Eye Redness` (static switch, False in Max and Chloe) do not appear in this shader's constant buffer.

### MI_Max01_Eye / MI_Chloe01_Eye
Both carry the same 46 compiled shaders (byte-identical DXBC) and the same expression set as `MM_Eye`; only the parameter overrides differ
(`Use Secondary Environment` True, `Enable Eye Redness` False). Max: Pupil Scale 0.72, Iris Radius 0.16, Iris Caustics 1.0, Limbus 1.8 / 4.0, Iris Depth 0.9. Chloe: 0.68, 0.168, 0.2, 1.8 / 4.18, 0.9.
With a 0.5 baked pupil the formula gives pupil / iris 0.31 (Max) and 0.26 (Chloe), 0.375 (Joyce), 0.44 (Kate) and 0.50 (Victoria); the earlier hand-fitted
targets (0.295, 0.295, 0.475, 0.43, 0.47) came from approximate screenshot measurements and from assumed baked sizes, so differences of a few hundredths are
measurement error. The numbers above 1 - 0.5 / Pupil Scale are what the file says; the baked pupil of each real iris texture decides the rest.

## All eye instances compared, and the Eye Redness permutation
Parameter values of every `MI_*_Eye` supplied so far (all use `MM_Eye`, `Use Secondary Environment` True, Env. Rotation Axis (0,0,1), Sclera Shadow Color (0.23, 0.083, 0.032)):

| | Max | Chloe | Joyce | Nathan | David | Kate | Victoria | Courtney |
|---|---|---|---|---|---|---|---|---|
| Iris texture | T_Max01_Eye | T_Chloe01_Eye | T_Chloe01_Eye | T_Chloe01_Eye | T_David01_Eye | T_Kate01_Eye | **T_Kate01_Eye** | T_Chloe01_Eye |
| Pupil Scale | 0.72 | 0.68 | 0.8 | 0.8 | 0.75 | 0.9 | 1.0 | 0.9 |
| Iris Radius | 0.16 | 0.168 | 0.175 | 0.16 | 0.16 | 0.185 | 0.185 | 0.185 |
| Iris Brightness | 0.8 | 1.0 | 1.0 | 1.0 | 0.3 | 0.8 | 0.7373 | 1.0 |
| Iris / Sclera Env. Weight | .3/.12 | .15/.15 | .3/.3 | .3/.3 | .3/.3 | .1/.1 | 1/1 | 1/1 |
| Iris Caustics (clamped to 0-1 in the shader) | 1 | 0.2 | 21.78 -> 1 | 21.78 -> 1 | 0.2767 | 21.78 -> 1 | 21.78 -> 1 | 21.78 -> 1 |
| Sclera Brightness | 0.9 | 0.7 | 0.73 | 0.6 | 0.65 | 0.77 | 0.7 | 0.6 |
| Veins Weight | 0.6 | 0.6 | 1.2 | 0.6 | 0.6 | 0.6 | 0.6 | 0.6 |

Victoria (both copies) shares Kate's iris texture and Joyce / Nathan / Courtney share Chloe's, so their baked pupil is the same as Kate's / Chloe's; only Pupil Scale differs.
Several instances were re-supplied byte-identical (Kate, Joyce, Victoria x3).

**`Enable Eye Redness` (static switch, True only in `MI_Kate01_Eye_E2_4C_CampusB_LD2`)** selects a different shader permutation (27 of its 46 shaders differ; decompiled pixel shader in
`decompiled_shaders/MM_Eye_Redness/`). The only change to the pixel maths is the eye-socket shadow: with `w = Eye Redness Weight` (1.0 in that instance; the parameter does not exist
in the plain permutation)
colour `lerp(Sclera Shadow Color, Eye Redness Color, w)`, radius `lerp(Sclera Shadow Radius, Eye Redness Radius, w)` and hardness `lerp(Sclera Shadow Hardness, Eye Redness Hardness, w)` replace the
plain shadow terms (Redness colour (0.469, 0.021, 0), radius 0.314, hardness 0.06). Everything else is identical. The add-on applies this when the static switch is on.

## Hair instances: static permutations and the constant-buffer map (checked, add-on already matches)
Each hair `MI_*` carries its **own** 98-shader set (MM_Hair has 115) because the static switches change the compiled code: Max and Chloe02 share the identical pixel shader (all strand maps on),
Chloe01 / ChloeChild01 / ChloeWheelchair01 have `Enable Strand Map for Scatter` off, Victoria additionally has the second-specular strand map off. `Enable Pixel Depth Offset` is off everywhere;
`Use Base Color Map` and `Use Roughness Map` are on everywhere. Decompiled pixel shaders of the three distinct permutations are in `decompiled_shaders/MM_Hair_permutations/`, each with its scalar slot list.
Reading those lists against the shaders (list entry i = constant-buffer component i; the tangent-map tiling is entry 0) confirms the formulas already in the add-on and shows what a disabled strand map does:
- enabled map: `s = 1 - (1 - tex(uv x Tile)) ^ Power`, then Scatter Weight / Specular Weight / Second Specular Weight multiply `s` (clamped to 0..1) and Roughness = `lerp(Min, Max, s_rough)`;
- **disabled map: the factor is 1**, so the pin is just `clamp(Weight)` (Scatter Weight 0.3 on Chloe01, Child and Wheelchair; Second Specular Weight 1 on Victoria) - the add-on skips the strand node in that case;
- `Desat` (0.01 on all of these) is `clamp(lerp(colour, luma(0.3, 0.59, 0.11), Desat))` on the base-colour map; the add-on additionally applies its hair calibration (see above);
- `Second Specular Shift` (2.5 default, Max 2.5, Victoria 0.64) is not read by the base-pass shader; it only drives the hair shading model's lighting, so it has no Blender counterpart.
Instance values: Max Roughness 0.35 - 0.5 (strand x4), Specular 1.6, Scatter 1.26 (strand x1.5), Second Specular 2 (shift 2.5); Chloe01 0.2 - 0.6, Spec 0.7, Scatter 0.3, Second 2.5; Chloe02 0.3 - 0.44, Spec 1, Scatter 3.1 (strand), Second 2.5;
ChloeChild01 0.3 - 0.5, tile 15, Spec 0.6, Scatter 0.25, Second 1; ChloeWheelchair01 0.35 - 0.45, Spec 1, Scatter 0.3, Second 1; Victoria01 0.35 - 0.63, Spec 2.3 with her own strand map, Second Specular Shift 0.64.
Iris textures aside, base-colour maps: T_Chloe01_Hair_BC, T_ChloeUnderwear01_Hair_BC (Chloe02), T_ChloeChild_Hair_BC, T_ChloeWheelChair_Hair_BC.
`MM_Hair` and `MI_Max01_Hair` were re-supplied byte-identical.

*Applied in the add-on:* the exact `Desat` step runs before the (separate, calibrated) hair saturation/value node, and the second specular (clearcoat) is `clamp(s_specular x Second Specular Weight) x 0.04` when `Enable Strand Map for Second Specular` is on, or `clamp(weight) x 0.04` when it is off (Victoria).

## Max's hair, colour (why the old calibration was wrong; applied)
`T_Max01_Hair_BC` is almost flat: a dark, saturated orange-brown (median 82, 51, 25, saturation 0.71) with fine vertical streaks. In game Max's hair is a light, muted ash-brown
(roughly 130, 105, 80 in the lit parts), so the shader must lighten and desaturate it. The base-pass shader (`MM_Hair`, Max permutation) shows how:
- `BaseColor = clamp(lerp(map, luma, Desat))` and nothing else touches the map (no tint, no gradient, no vertex colour; the only interpolants are the tangent frame and UV).
- G-buffer **Metallic = Scatter = clamp(Scatter Weight x strand)** (Max 1.26 x the strand map, so about 0.55 on average with streaks). The deferred ambient terms are
  `BaseColor x (1 - Scatter)` for diffuse and `lerp(0.08 x Specular, BaseColor, Scatter)` for specular, so a high Scatter moves energy from diffuse into a colour-tinted lobe.
- The direct-light term (the hair BxDF written into the same pass for the sun) is
  `L x 2 pi x 0.5 x E(BaseColor) x T x [ R + sqrt(BaseColor) x Scatter x c / pi + TRT ]`: **R** is white (Specular Weight x strand x Gaussian x Fresnel), **TT** takes
  `sqrt(BaseColor)` weighted by Scatter, **TRT** takes `BaseColor ^ (0.8 / cos theta)` weighted by Second Specular Weight x strand, `E` is a multi-scatter energy factor
  (`1.332 - 0.332 + 2.04 b - 4.795 b + 2.755 b` clamped to >= 1) and `T` a transmittance LUT lookup (`t10`, row 0.625).
  The square root of a linear colour such as (0.085, 0.033, 0.010) is (0.29, 0.18, 0.10), i.e. sRGB (148, 118, 88): lighter and much less saturated than the map, which is the in-game look.
The add-on now feeds Principled with `lerp(BaseColor, sqrt(BaseColor), Scatter)` (per pixel, Scatter including the strand map; a disabled Scatter strand map gives the constant `clamp(Scatter Weight)`),
instead of the earlier saturation x0.92 / value x0.88 grading. `Hair Calibration` (saturation / value, now 1.0 / 1.0) and `Scatter Mix (TT lobe)` (1.0) stay editable on the material.
Checked on Max's mesh with a neutral light: hair / skin brightness 0.50 (earlier build 0.35, game about 0.55 - 0.6) and an ash-brown hue matching the screenshot (hair R:G:B 1 : 0.80 : 0.63 against 1 : 0.77 : 0.59 in game).
Not reproduced: the transmittance LUT. The dark roots are handled in the next section.

## Hair dark roots (applied, revised)
Nothing in the material or the hair shader produces them: the supplied instances have no AO map in use (`AO Weight` is absent on Max / Chloe and 0 on Kate / Victoria; their `AO Map` is the unused
`T_David01_Hair_StrandMap`, and `Enable Pixel Depth Offset` is off), the base-colour map is flat, and the pixel shader's only inputs are UV and the tangent frame (no vertex colour). The dark crown, parting and inner layers in game
are therefore the engine's ambient occlusion / self-shadowing of the hair cards. A first version used the cards' V coordinate as a root-to-tip ramp; it correlates only weakly with the real distance from the scalp (0.19), so it
was replaced by a **geometric occlusion baked at import**: for every hair vertex 20 rays (Fibonacci sphere, 4.5 cm long) are cast against the whole character mesh (scalp, hat, other cards); the hit fraction, normalised to the 5th - 95th percentile,
is stored in the point attribute `ue_hair_occ`. The hair material (flag `ue_hair`) multiplies base colour and specular by `1 - Root Darkening x smoothstep(ue_hair_occ)` (`Root Darkening` 0.85, editable on the material).
Without the attribute (material-only import) the term is 0, i.e. no darkening.
Calibration against the user's Blender / in-game screenshots of Max (material preview): the hair was far too light and blond because the sqrt blend was applied at full strength on a bright specular. The colour is now `sqrt(BaseColor)` mix
x `Hair Value` 0.8, and the hair specular level is scaled by 0.5 (the game's R lobe is a narrow white lobe, Blender's broad highlight overshoots). Test render hair R:G:B 1 : 0.81 : 0.65 (game about 1 : 0.77 : 0.59).

## Chloe's pupil in game versus Blender
Measured on the user's screenshots, the game pupil reads about 0.4 of the iris radius against about 0.18 in Blender with `Pupil Scale` 0.68 (the formula `1 - baked / Pupil Scale` is exact for the material as authored). The game screenshot is of a dark room;
the Siren engine very likely drives `Pupil Scale` at run time (a scalar parameter of the instance) so pupils dilate in the dark, which a static cooked `MI_Chloe01_Eye` cannot show. To match a dark scene, raise `Pupil Scale` on the material
(about 0.85 gives the in-game size with a 0.5 baked pupil). Also in game the pupil is only slightly darker than the iris (the cornea reflection lifts it), unlike Blender where it is almost black.


## PhysicsAsset (`CH_*_Physics.uasset`) (applied)
Tagged properties only, so `read_tagged` is enough (no native blob to walk). Exports: one `PhysicsAsset` (arrays `SkeletalBodySetups`, `ConstraintSetup`, `BoundsBodies` of export indices, `ThumbnailInfo`), one `SkeletalBodySetup` per body and one `PhysicsConstraintTemplate` per joint. Defaults are not serialized, so absent keys mean the engine default.
- **Body**: `BoneName`, `AggGeom` with `BoxElems` (`Center`, `Rotation` as a FRotator in pitch/yaw/roll order, `X/Y/Z` = full side lengths in cm, `RestOffset`, `bContributeToMass`); the other element arrays (`SphereElems`: `Radius`; `SphylElems`: `Radius`, `Length` = cylinder part; `ConvexElems`) use the same Center/Rotation. The elements are in the bone's local space (UE, cm): world = bone matrix * T(Center) * R(Rotation). Only boxes occur in the five character assets. Trailing bytes after the tags are the cooked collision blob, not needed here.
- **Constraint** `DefaultInstance`: `ConstraintBone1` (child), `ConstraintBone2` (parent), `JointName`, `Pos1`, `Pos2`, `PriAxis1/2`, `SecAxis1/2`. Frame = X `PriAxis`, Z `SecAxis`, Y = Sec x Pri (engine defaults X=(1,0,0), Z=(0,0,1), Pos 0). `Pos2` is the child joint's position in the parent's space.
- **No skeleton reference** in the file. Checked against CH_S_Max01's skeleton: rebuilding bone world positions as W(child) = W(parent) * T(Pos2) matches every constrained bone to 0.01 cm, with the root bone `Reference` carrying the skeleton's own 90 degree rotation (quat -0.707,0,0,0.707) that makes Maya's Y-up into Z-up. The frame *orientations* do not equal the bone orientations (arm and roll bones have frame2 turned 90 degrees about X while the bones' relative rotation is identity): they encode twist axes, so only positions are used when a skeleton has to be rebuilt.
- Placement was verified by rendering the boxes over the Max mesh: head, chest, pelvis, limbs and feet (including the rotated forearm and foot boxes) enclose the matching body parts.
- Blender: shapes are bone-parented. Blender measures bone children from the bone tail, so the add-on reads the parent matrix back and stores its inverse (`matrix_parent_inverse`); the object then sits at the exact world matrix and follows the bone.

## Split import
The mesh sections (`sections`: material index, first index, triangle count) already drive `tri_mat`. *By Material* groups triangles by the material actually used (slots that resolve to the same material merge), *By Section* by section. Each part is built from the selected triangles with vertices compacted, and UVs, normals, weights and the hair occlusion attribute sliced by the same vertex map. The occlusion is computed once on the whole mesh so the split hair keeps the same roots. Triangle counts of the parts add up to the whole mesh (checked on CH_S_Max01: 11 parts, 67,556 triangles).


## Nine more eye instances: Max, Chloe, Joyce, David, William, Warren, Nathan, Victoria, Kate (checked, add-on already matches)
All nine are `MM_Eye` instances with the same static permutation (`Use Secondary Environment` on, `Enable Eye Redness` off) and **all 46 embedded DXBC shaders hash-identical to MM_Eye's**, so there is no new shader to decompile: the pixel shader in `decompiled_shaders/MM_Eye/` is the one they run. Max, Chloe, Joyce, David, Nathan, Victoria and Kate have exactly the same parameters, vectors and textures as the instances analysed earlier. William and Warren are new instances; they need no code, the parameters feed the existing exact eye maths:

| | Iris Radius | Pupil Scale | Iris Bright. | Iris Env W | Sclera Bright. | Sclera Env W | Sclera colour | Iris texture |
|---|---|---|---|---|---|---|---|---|
| William | 0.16 | 0.8 | 1.0 | 0.3 | 0.6 | 0.3 | (0.615,0.531,0.531) | T_Max01_Eye |
| Warren | 0.165 | 0.8 | 0.3 | 0.1 | 0.5 | 0.1 | (0.615,0.531,0.531) | T_David01_Eye |

Both share Joyce's Limbus (2.087 / 3.757), Veins 0.6, Iris Caustics 21.78 (clamped to 1 as the G-buffer metallic), Sclera Shadow Hardness 0.3451 (William) / 0.5 (Warren) and Radius 0.38 / 0.39. Warren's very low Iris Brightness (0.3, like David's) makes his irises dark. Full parameter tables for all nine: `decompiled_shaders/MM_Eye/instances_*.txt`.


## GlobalShaderCache-PCD3D_SM5.bin (decompiled; applied to the eye material)
**Container.** A sequence of zlib streams (2,223 of them), each holding one shader-code block: 24 zero bytes of header, then a `DXBC` container (size field at +24). 1,480 unique shaders: 889 pixel, 497 compute, 85 vertex, 4 geometry, 5 other. Reflection data is stripped, so the shader class names are not stored beside the code; the engine's `F...` type names are in the file's name table but are not linked to the blobs. They are identified by their constant-buffer layout instead: `cb0[183]` is the View uniform buffer, and the deferred-light shaders have `cb1[9|10]` (DeferredLightUniforms) and branch on the G-buffer shading-model id. `decompiled_shaders/GlobalShaderCache/index.csv` lists every shader (stage, instruction count, buffers, textures, compared ids, tag); `extract_global.py` reproduces the dump; `GlobalShaderCache_all_shaders.zip` holds all 1,480 `.dxbc` and their disassembly. Decompiled in full: `DeferredLightPS` (smallest of 36 permutations, 1,481 lines of GLSL) and `ReflectionEnvironmentSkyLightingPS` (46 permutations).

**Deferred light, shading-model switch** (`switch r1.x` = GBuffer B.a & 15): case 1 default lit, 2 subsurface, 3 preintegrated skin, 4 clear coat, 5 SSS profile, 6 two-sided foliage, 7 hair, 8 cloth, 9 **eye**, 14 (engine special). The hair case is the Marschner-style model already used for the hair material (sqrt(base) transmission lobe, `0.8/cos` TRT tint, `0.953479 F + 0.046521`), which confirms the earlier hair derivation.

**Eye (case 9), exact.** G-buffer inputs written by `MM_Eye`'s pixel shader (verified in `MM_Eye_PS.glsl`):
- B.x ("Metallic") = clamp(Iris Caustics, 0, 1); B.y = Specular; B.z = Roughness (iris/sclera blend).
- CustomData.yz = octahedral world-space **iris normal** I; CustomData.w = 1 - smoothstep(smoothstep(clamp((IR - d) / 0.045))), i.e. the iris mask is `1 - w`, a wider ramp (0.045 UV) than the colour mask's 0.035. CustomData.x = a constant slot that the light ignores.
Light evaluation, per light (L toward the light, V to the viewer, N the shading normal, M = IrisMask):
```
k  = clampedIrisCaustics * M
C  = normalize( lerp(I, -N, k) )                       // caustic normal
iNoL = sat(I.L);  P = 12 - 11*iNoL                     // power 12 (light along the iris axis: 1)
Caustic = 0.8 + 0.2*(P+1) * pow(sat(C.L), P)
diffuse = lerp( sat(N.L), iNoL*Caustic, M ) * (1 - F) * DiffuseColor / pi
specular = GGX (D, Smith-joint Vis) with N, F0 = 0.08 * Specular, roughness as written, * sat(N.L)
```
So the iris is lit like a flat disc (I.L has no sphere falloff) with a glow of up to 0.8 + 0.2(P+1) (about 3.4 when the light is nearly sideways and lines up with the caustic normal); the sclera uses plain N.L. This **corrects an earlier note**: the clamped Iris Caustics is the caustic weight (it scales how far the caustic normal swings toward -N), and the *iris mask* is CustomData.w. The reflection pass (`ReflectionEnvironmentSkyLightingPS`) forces Metallic to 0 for eyes (shading ids 9 and 5), so the iris is never metallic for ambient reflections either.

**In the add-on.** Blender has no per-light hook, so the caustic is still a self-illumination stand-in; it now uses the light pass's own iris mask (0.045 ramp) and `clamp(Iris Caustics) * 0.10`. The exact formulas above are what an OSL/custom-light implementation would use.

## Pupil Dilation (Chloe, Joyce, Nathan)
The MM_Eye pupil formula is exact for the raw instance value, but with Chloe's real iris texture (`T_Chloe01_Eye`, baked pupil about 0.46 of the iris;
the earlier calibration had used Max's texture, 0.5) the result was visibly smaller than in game screenshots. Instances whose iris map is `T_Chloe01_Eye`
(Chloe 0.68, Joyce 0.80, Nathan 0.80) now get `Pupil Scale x 1.15` (`EYE_PUPIL_DILATION` in the add-on). Chloe: 0.68 -> 0.78. The factor is an empirical
fit to screenshots, not a decoded value. The raw value is kept in the material property `Pupil Scale (MI value)`, and the multiplier in
`Pupil Dilation (applied)`; the exposed `Pupil Scale` property drives the node, so it can be changed per material (set it back to the MI value for the raw formula).

## MM_Eye / eye instances from FModel JSON (Dana, Frank, Grant added)
The JSON exports (MM_Eye plus ten instances) carry parameter names, defaults and overrides but no expression wiring (every `Expression` is null, only
`ExpressionName` strings), so they confirm the decompiled graph rather than change it.
- All 25 MM_Eye scalar defaults, 4 vector defaults and the two static switches (`Use Secondary Environment` = true, `Enable Eye Redness` = false) equal
  the values the add-on already assumed; nothing changed. The seven instances already built in (Max, Chloe, Joyce, David, Kate, Nathan, Victoria) match the JSON value for value.
- New built-in presets (used when the .uasset instance is not found): `MI_Dana01_Eye` (Iris Scale 0.92, Iris Radius 0.195, Pupil Scale 0.70, Iris Brightness 0.4,
  own `T_Dana01_Eye`), `MI_Frank01_Eye` (Iris Radius 0.15, Pupil 0.73, Iris Brightness 0.15) and `MI_Grant01_Eye` (Pupil 0.80, Veins 1.2, Iris Specularity 0.68);
  Frank and Grant share `T_David01_Eye`. Dana's Iris Scale is the first instance to override that parameter (the iris map is scaled about the centre by it).
- `Iris Caustics` of 21.78 (Dana, Grant, Joyce, Kate, Nathan, Victoria) is clamped to 1 by the shader, as before.
- `Pupil Dilation` (x1.15) still applies only to instances using `T_Chloe01_Eye`.

## EP1 animals (Birds, BlueJay, Butterfly, Doe, Dog, Rabbit, SeaGull, Squirrel) and standalone Skeleton assets
- All eight skeletal meshes and nine physics assets (Doe has two: `CH_Doe_Physics` and `CH_Doe_PhysicsAsset`, identical contents) load with the existing parsers; the physics assets
  match their armatures 100% by bone name and sit inside the mesh bounds. Nothing new in the formats. Root bone is `Root` (Butterfly, Doe, Squirrel) or `Reference`
  (Birds, BlueJay, SeaGull, Rabbit); `bConsiderForBounds` appears as an extra body property and is ignored.
- Box sizes are full lengths, same as for Max: Doe's limb boxes match the extent of the vertices skinned to the bone to within a few percent. Several body boxes
  (Head, Hips; the Dog's single Hips box is 1.55 x 1.06 x 0.79 m for a 1.2 m long dog) are simply loose in the game data and are imported as they are.
- Most animal physics assets are tiny: Birds / BlueJay / Butterfly / SeaGull have one body (Hips or Root) and 3-11 constraints, Rabbit 2 bodies, Squirrel 3, Dog 1 body and 31 constraints, Doe 25 bodies and 33 constraints.
- Standalone `Skeleton` assets (`CH_Doe_Skeleton`) now import as an armature (reference pose from the asset; matches the mesh's own armature to 0.1 mm).
- The mesh materials (`MI_Doe01`, `MI_Dog01_Body`, ...) were not among the uploads, so the meshes import with the grey fallback material until those files are in the Content folder.


## Exporter notes (v0.6.0)

* Package patching: the header (names, imports, exports) is kept byte for byte. Only each export's SerialSize / SerialOffset and BulkDataStartOffset (summary, found by value, 8 bytes after the end of the asset-registry offset) are recomputed; an unchanged repack reproduces the original bytes (checked on 155 packages).
* Texture rebuild: properties and the 12-byte tail are kept; the mip table is regenerated. Mips that the template stored in the end region (bulk flags 0x401, offsets relative to the end of the exports) go there again, small trailing mips stay inline (0x48, absolute offset = position after the offset field). The skip offset after the pixel format FName points to the end of the platform data.
* Encoders: BC1 = inset bounding box endpoints (3-colour mode when alpha < 128 texels exist), BC3 = BC4 alpha + BC1 colour, BC5 = two BC4, BC4 = block min/max 8-value mode. Mean error against the source image about 0.9 / 255 on the sample textures.
* Physics: a tagged-property walker records the byte position of each value (`walk_tagged`); only floats that exist in the template are overwritten, and only when they differ from the stored value.
* Meshes: positions are float32 at the position buffer, packed tangents are 8 (or 16 hi-precision) bytes per vertex with TangentZ in the second half, UVs half or full float, skin weights are `[local bone index x k][uint8 weight x k]` per vertex through the section bone map, weights re-quantised to sum to 255.


## MorphTarget export (SkeletalMesh packages)

After the tagged properties (`BaseSkelMesh` = 1-based export index of the mesh): int32 object-guid flag (0), FStripDataFlags (2 bytes), int32 LOD count, then per LOD model: int32 delta count, `count x 28` bytes (FVector PositionDelta in cm, FVector TangentZDelta, uint32 SourceIdx = vertex index in the LOD0 render vertex buffer, i.e. the importer's vertex id), int32 NumVertices, int32 SectionIndices count + values, int32 bGeneratedByEngine. Verified on CH_M_Chloe01 (48 morphs, e.g. Cheek_Puffer_L: 600 deltas, max 0.625 cm).

Morph export rewrites only the PositionDelta of the existing 28-byte delta records (same count, same export size), so no other export's absolute offsets move.

Morph TangentZDelta = change of the vertex normal caused by the morph (area-weighted vertex normals of morphed minus base mesh, sign as stored; correlation 0.98 with the stored values on CH_M_Chloe01). The exporter adds (new normal delta - normal delta of the template geometry) to the stored value, only for morphs whose positions changed.

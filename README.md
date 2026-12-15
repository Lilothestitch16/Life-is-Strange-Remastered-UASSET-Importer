# Life is Strange: Remastered – UASSET + UMAP Importer (Blender Add-on)

Imports cooked **Unreal Engine 4.23** assets from *Life is Strange: Remastered* straight into Blender – no UE editor, no intermediate FBX.

- Static and skeletal meshes (with normals and UVs)
- Skeletons, bone hierarchy and skin weights
- Materials and textures (shader approximations rebuilt from the material-instance parameters)
- **Physics assets** (`PhysicsAsset`): collision bodies and constraints, attached to the bones
- Optional **split by material / triangle set** (one object per material or per render section)
- Levels (`.umap`): placed meshes, foliage/instanced meshes, lights, sky, fog, volumes, reflection captures
- **Standalone textures** (`Texture2D` `.uasset` → Blender images, optional PNG/TGA/DDS) and **standalone materials / material instances**

Single file: `import_uasset_ue423.py` (Blender 2.93+, developed and tested against Blender 5.1).

---

## Installation

1. Blender → **Edit → Preferences → Add-ons → Install…** (in Blender 4.2+: the drop-down arrow → *Install from Disk…*).
2. Pick `import_uasset_ue423.zip` (or the `.py` itself) and enable **UE 4.23 .uasset Importer (Life is Strange Remastered)**.
3. Three entries appear under **File → Import**:
   - **Unreal Asset / Map (.uasset, .umap, UE 4.23)** – meshes, characters, levels
   - **Unreal Texture (.uasset, UE 4.23)** – textures on their own
   - **Unreal Material / Instance (.uasset, UE 4.23)** – materials on their own

## What you need

The add-on reads the `.uasset` / `.umap` files only. Everything else comes from the extracted game files:

| You provide | Used for |
|---|---|
| **Content folder** – the folder that `/Game/` maps to in your extracted game | Finding materials, skeleton assets, textures and level meshes by their game path |
| **Texture folder** (optional) – textures exported to PNG / TGA / DDS (e.g. with FModel) | Image textures. Without them materials get flat placeholder colours |

Assets are looked up by game path first; if not found there, by file name anywhere under the Content folder (or the mesh's folder), so slightly misfiled files still work.

## Usage

### Characters and props
1. *File → Import → Unreal Asset / Map*.
2. Set **Content Folder** (and **Texture Folder**).
3. Select one or more mesh `.uasset` files (e.g. `CH_S_Max01.uasset`) and import.

You get a mesh, an armature, vertex groups with skin weights, and materials. Characters share a skeleton asset (e.g. `CH_M_Joyce01B_Skeleton`); with **Use Full Skeleton Asset** on, the armature contains every bone of that skeleton, including unused facial bones, so animations/poses line up. Bone matching is case-insensitive (UE names are).

**Split the mesh:** **Split Mesh** defaults to *By Triangle Set (Selection)*; you can set it to *One Object* for a single object, *By Material* (one object per material; slots that share a material are merged) or *By Triangle Set (Selection)* (the default) (one object per render section, i.e. per contiguous triangle range the engine draws with one material; names are `<mesh>_Sec00_<material>`). Every part keeps UVs, normals, skin weights (vertex groups, Armature modifier), only its own materials and, for hair, the baked root occlusion. Parts hang under the armature, or under an empty named like the mesh when there is none (static meshes, or *Import Skeleton* off). Meshes with only one material/section are not split, and level (`.umap`) imports are never split.

### Physics assets
Select a `*_Physics.uasset` (e.g. `CH_Max_Physics`, `CH_Gen_L_Physics`) in the same importer. Import the character mesh first: the physics file does not contain a skeleton, so the add-on attaches to the armature in the scene (active, selected or any) whose bone names match (at least 60%).
- **Collision bodies** become wire-frame objects (box / sphere / capsule / convex hull) parented to their bone, with the engine's transform. They carry custom properties `ue_physics`, `ue_bone`, `ue_shape` and are hidden from renders.
- **Constraints** become empties (arrows) at each joint, parented to the child bone, with `ue_bone1` (child) and `ue_bone2` (parent).
- Everything goes into a collection named after the asset. **Physics: Skeleton = Rebuild From Constraints** (or no matching armature) builds an armature from the constraints, which carry every joint position; bone orientations are not stored there, so that rig has no rotations except the engine's root.
- If the armature was imported at another scale than the **Scale** option, the shapes follow the armature's scale. Limits and motors are not stored in these assets (engine defaults), so no joint limits are created.

### Textures on their own
**File → Import → Unreal Texture (.uasset, UE 4.23)** loads one or more `Texture2D` files as Blender images (multi-select works).

| Option | Default | Meaning |
|---|---|---|
| Pack Into .blend | on | Store the pixels in the .blend so it needs no image files |
| Auto Colour Space | on | Non-Color for textures the game marks as linear (sRGB off, normal maps, masks) |
| Keep Alpha | on | Off = alpha ignored (Alpha Mode *Channel Packed*). Many game textures use alpha as a mask, not opacity, and Blender would otherwise darken the colour where alpha is 0 (e.g. `T_Victoria01_Hair_BC`) |
| Also Save Image File | off | Also write PNG / TGA / DDS (format + folder below it) |

### Materials on their own
**File → Import → Unreal Material / Instance (.uasset, UE 4.23)** builds Blender materials from `Material` / `MaterialInstanceConstant` files (multi-select works). Textures and the parent material (`MM_*`) are found under the Content folder or by file name.

| Option | Default | Meaning |
|---|---|---|
| Content Folder / Texture Folder | – | As for meshes (empty = add-on preferences, then auto-detect) |
| Split Mesh | By Triangle Set (Selection) | One Object / By Material / By Triangle Set (Selection) |
| Decode Textures In Parallel | on | Decode a character's `.uasset` textures on several threads before building materials |
| Bake Hair Root Occlusion | on | The geometric occlusion that darkens hair roots (about 0.5 s per character); off = flat hair |
| Physics: Collision Bodies | on | Create the physics asset's collision shapes |
| Physics: Constraints | on | Create an empty per joint |
| Physics: Skeleton | Use Scene Armature | Attach to a matching armature, or always rebuild one from the constraints |
| Flip Normal Green (DirectX) | on | As above |
| Assign To Selected | Don't assign | Replace the active slot, or add a new slot, on every selected mesh |
| Fake User | on | Keep the material even if nothing uses it |

The info line after each import names the parent material and the builder used (e.g. `parent MM_Hair -> hair`), and lists missing parents/textures.

### Levels
Select a `.umap`. The importer creates, grouped into collections:

- **Meshes** – every static/skeletal mesh actor, placed with its UE transform (Y mirrored, 1 UE unit = 1 cm → 0.01 m)
- **Instances** – foliage and instanced-mesh components, one lightweight object per instance sharing one mesh datablock. If the mesh asset is missing, a vertex cloud (one vertex per instance) is created instead
- **Lights** – point, spot, directional and rect lights, with colour, cone angles and an approximate energy conversion
- **Sky / fog / volumes / reflection captures** – sky light → world colour, exponential fog, brush/volume bounds, reflection spheres sized by influence radius

Levels that stream in other maps (e.g. `E1_1A` → `E1_1A_AMB`, `_BackgroundC`, `_FX` …) list those sublevels in the import report. Import each `.umap` separately.

## Setting folders

Blender can't open a folder browser from inside the import dialog (it shows *"Cannot activate a file selector dialog, one already open"*), so **Content Folder**, **Texture Folder** and **Export Folder** are plain text fields there: paste or type the path. To pick them with a folder browser and have them remembered, set them under **Edit → Preferences → Add-ons → (this add-on)**; the dialog fields fall back to those when left empty.

## Options

| Option | Default | Meaning |
|---|---|---|
| Scale | 0.01 | UE centimetres → Blender metres |
| Import Normals | on | Use the mesh's stored normals |
| Import Skeleton + Weights | on | Armature and skin weights |
| Import Materials | on | Rebuild materials |
| Use Full Skeleton Asset | on | Build the armature from the shared Skeleton asset |
| Flip Normal Green (DirectX) | on | UE normal maps are DirectX-style; Blender expects OpenGL. Turn off if lighting looks inverted |
| Content Folder | – | Where `/Game/` lives (text field; falls back to the add-on preferences) |
| Texture Folder | – | Exported images (PNG/TGA/DDS) |
| Level: Import Meshes | on | Also import meshes the level uses |
| Level: Sky Light to World | on | World background from the Sky Light |
| Level: Light Strength | 1.0 | Multiplier on converted light energy (UE exposure is automatic, so tweak by eye) |
| Level: Max Instances | 5000 | Cap per instanced component |
| Bag On Void Slot | on | Meshes like `CH_S_MaxDarkRoom01` mark the bag with the blank-out material `CH_NPC_Void`; use the character's `MI_<name>_Bag_Inst` there if it's in the Content folder (otherwise the slot is transparent) |
| Export Textures | off | Also write every texture decoded from a `.uasset` to image files |
| Format | PNG | Export format: PNG, TGA or DDS |
| Export Folder | – | Destination; empty = `Textures_Exported` next to the imported file |
| Print package info to console | on | Debug dump |

## Converting textures (PNG / TGA / DDS)

- **Standalone:** use **Import → Unreal Texture** and tick *Also Save Image File*, or select `Texture2D` files in the main importer with **Export Textures** ticked. Either way the texture is also loaded into Blender.
- **While importing meshes/levels:** with **Export Textures** on, every texture the materials decode from a `.uasset` is also written to the export folder.
- **PNG** is lossless; **TGA** is uncompressed 32-bit (top-left origin); **DDS** keeps the game's original DXT1/DXT3/DXT5/BC5 blocks (largest mip only, no mip chain) and falls back to uncompressed BGRA for other formats.
- BC5 normal maps are written with Z reconstructed for PNG/TGA; DDS keeps the raw two-channel data. Supported source formats: DXT1/3/5, BC5, B8G8R8A8, G8 (others are skipped with a console message).

## Materials

UE's cooked materials have their node graphs stripped; only the instance parameters survive. The add-on therefore rebuilds the known Siren base materials (`MM_CharacterBody`, `MM_Skin`, `MM_SkinWithWrinkles_Hero`, hair, eye, teeth, eyelash, eye shadow…) as Principled-BSDF approximations driven by those parameters.

- **Eyes:** iris radius/scale, pupil, brightness etc. are exposed as custom properties on the material (e.g. **Pupil Scale**) with drivers wired to the shader, so you can tweak them without opening the node tree. The eye maths is the game's own, decoded from the shader and its constant buffer: the iris texture is remapped radially from its own pupil edge outward by the raw **Pupil Scale** (visible pupil / iris = 1 - baked / Pupil Scale), with the exact iris/sclera mask, limbus darkening, vein and eye-socket shadow formulas (see `FORMAT_NOTES.md`, "MM_Eye exactly"). The view-dependent iris parallax (Iris Depth) is not reproduced. The `Enable Eye Redness` variant (red eye-socket shadow) is supported. Catchlights are reflections of the game's real six-spot cube map (`TX_FX_EyeHighlights_SixPoint_ENV`, found under the Content folder); without that file two fitted spots are used. The cube is fixed in world space, so the catchlights move when the character turns; adjust **Env. Orientation X/Y/Z (deg)** on the material, or set **Env: Real Cube (0/1)** to 0 for the old camera-fixed look. The iris caustic lift is approximated (the game's exact MSM_Eye light model, decoded from the engine's global shader cache, is in `FORMAT_NOTES.md`). The game appears to widen pupils in dark scenes at run time (instances only store the default), so raise **Pupil Scale** on the material to match a dark in-game shot.
- **Built-in eye presets:** the nine decoded instances (Max, Chloe, Joyce, David, William, Warren, Nathan, Victoria, Kate; all `MM_Eye`, same shader) are embedded, so a mesh whose `MI_<name>_Eye.uasset` is missing from the Content folder still gets the right parameters (the report lists it as a built-in preset). The iris/sclera textures still have to be found by name.
- **Hair:** `MM_Hair` is rebuilt from its parameters with the engine's default strand map (embedded, so no extra file is needed). The strand factor is the shader's `1 - (1 - texture)^Power` per channel (tiling and power from the instance), gated by each `Enable Strand Map for ...` switch (a disabled map counts as 1, as in the game, so Chloe01, Child, Wheelchair and Victoria differ from Max). It drives roughness (`lerp(Min, Max, s)`), specular, the sheen and the second-specular clearcoat, plus the along-strand anisotropy. `Desat` is applied exactly (blend toward grey), then the colour is `lerp(colour, sqrt(colour), Scatter)` per pixel, which is how the game's hair lighting (its transmitted lobe uses the square root of the map) turns Max's dark orange map into the light ash-brown seen in game. The dark roots seen in game (the engine's occlusion of the hair cards) are rebuilt from a geometric occlusion baked into the `ue_hair_occ` attribute at import; **Root Darkening** controls its strength. An editable *Hair Calibration* node (saturation/value, 1.0/1.0) and *Scatter Mix (TT lobe)* are on the material.
- **Other families:** EP1-era NPC materials (`MT_M_*`, e.g. the Chloe wheelchair), Dark Room paint variants (`MM_PaintSplat_Head` is built as skin; paint overlay not reproduced), eye shadow slots that the mesh points at the teeth material, unpainted texture atlases (Joyce, filled and padded) and the engine's blank-mask placeholder are handled; see `FORMAT_NOTES.md`.
- **Skin:** colour tint and texture adjustments are applied; `Base Color Saturation` is treated as a desaturation amount.
- **Outfit variants** (`MI_MaxBra01_*`): if the variant material file isn't found, the base character's material is used and the report says so. Provide the variant `MI_*` files and their textures for the exact look.
- Textures tile (UV wrap = Repeat); planar eye maps are clamped.
- Colour textures whose alpha isn't opacity are read as RGB only.

## Limitations

- **Approximate shaders** – skin subsurface, hair PDO (pixel depth offset), AO map and per-strand tangent perturbation (strand-map streaks in specular/roughness/scatter and the along-strand highlight are reproduced), eye caustics (approximated) and iris depth parallax (not reproduced), the hair `Second Specular Shift` and some environment weights are not reproduced.
- **Paint overlays** (`AnimationProgress` on `MM_PaintSplat_*`) are ignored; instances at progress 0 look correct.
- **Hair root darkening (a baked occlusion approximation), hair brightness and the second-specular strength are calibrated by eye** against game screenshots for a handful of characters (see `FORMAT_NOTES.md`; the decompiled shaders are in `decompiled_shaders/`); other characters follow the same curve and may be slightly off.
- **Baked lighting is not importable** – `*_BuiltData.uasset` files (lightmaps, shadow maps, probes) are declined with a message.
- **Light units** are an estimate; adjust *Light Strength*.
- **Level meshes need their assets** – referenced `ST_*` meshes must exist under the Content folder, otherwise you get empties / vertex clouds at the right positions.
- **Level static-mesh import is only lightly tested on real data**; skeletal characters, lights and placement are well covered.
- Only **UE 4.23 cooked, unversioned packages** from this game are supported. No animations, no `.uexp`/`.ubulk` streaming beyond what the importer already reads, no Niagara/Blueprints/landscape.

## Troubleshooting

| Symptom | Fix |
|---|---|
| Materials are flat colours | Set **Content Folder** and **Texture Folder**; check textures exist as images/uassets |
| Normals look inverted / bumpy | Toggle **Flip Normal Green** |
| Material shows white/grey where it shouldn't | Provide the `MI_*` file and its textures; check the report for substitutions and for *material file(s) not found* |
| Part of a character is pure black | Often a texture whose alpha is 0: use the importer's current version, or *Keep Alpha* off when importing the texture alone; also check for an unmapped parent material (`MM_*`) in the info line |
| Two slots share a name / teeth black | The mesh points the eye-shadow slot at the teeth material; the importer remaps it to `MM_EyeShadow` automatically |
| Level shows axes instead of meshes | Mesh assets not under the Content folder (see the report's list) |
| Import "CANCELLED" on a `_BuiltData` file | Expected – baked lighting only |
| Too many objects in a level | Lower **Max Instances** |

Console output (Window → Toggle System Console on Windows) shows parse details.

## Notes

Reverse-engineering notes (package layout, property decoding, instance matrices, shader calibration) are in `FORMAT_NOTES.md`.

This is a community tool for personal/modding use. It is not affiliated with Square Enix, Deck Nine or Epic Games; you must supply your own legally obtained game files.

**Eye pupil size.** Instances that use `T_Chloe01_Eye` (Chloe, Joyce, Nathan) get Pupil Scale x 1.15 to match in-game pupils; edit the material's *Pupil Scale* custom property to change it (the raw MI value is stored as *Pupil Scale (MI value)*).

**More eye presets.** `MI_Dana01_Eye`, `MI_Frank01_Eye` and `MI_Grant01_Eye` are built in (12 eye instances in total), taken from the FModel JSON exports.

**Skeleton assets.** A lone `Skeleton` .uasset (for example `CH_Doe_Skeleton`) imports as an armature. The EP1 animals (Birds, BlueJay, Butterfly, Doe, Dog, Rabbit, SeaGull, Squirrel) and their physics assets import with the normal options.


## Exporter (File > Export > UE 4.23 Asset patch)

The exporter **patches the original .uasset** of everything you imported: it re-reads the source file (the path is stored on the Blender object / image as `ue_source`), replaces the changed data and writes a copy into the folder you choose (plus the `.uexp` when the original has one). Originals are never modified. An asset you did not change is skipped (or written byte-identical with *Only Changed Assets* off).

| Asset | What is written back |
|---|---|
| Texture2D | Pixels of the Blender image, any size: BC1 / BC3 / BC5 / BGRA8 / G8 as in the original, new mip chain, same bulk-data layout and properties |
| PhysicsAsset | Box / sphere / capsule transforms and sizes (edit the wire-frame objects), constraint frame 1 (move / rotate the empties) |
| StaticMesh / SkeletalMesh | LOD0 vertex positions, normals (and tangents), UV0, skin weights (vertex groups named like the bones) |

Limits: meshes must keep their vertex count and triangles (edit, don't add or delete; objects from a split import are matched through the `ue_vid` vertex attribute); a skin weight can only use bones of its section's bone set; bounds, LOD1+ and the Skeleton asset's bone transforms are not rewritten; PhysicsAsset properties stored as the default value (zero Center, identity Rotation, Pos1 = 0) cannot be added in place and are reported; convex hulls are not exported. The output has not been loaded in the game or the engine: keep your originals.


## Morph targets

**Import Morph Targets** (import dialog, on by default) turns every `MorphTarget` export of a SkeletalMesh package into a shape key (a *Basis* key plus one key per morph, value 0, range 0..1). Split imports get the keys on each part that the morph touches. Only LOD0 position deltas are used; tangent deltas are ignored. **Export Morph Targets** (export dialog, on by default) writes the shape keys back: each key whose name matches a MorphTarget of the mesh package updates that morph's position deltas (key minus Basis) and, for morphs you changed, their tangent (normal) deltas. The vertex set of a morph is fixed: vertices outside the original morph that you move are reported and skipped, and morphs you didn't change are left byte-identical.

## Previews

<img width="1920" height="1080" alt="image" src="https://github.com/user-attachments/assets/7d9b264e-8b09-4924-952b-070cf4ce1e93" />
<img width="1920" height="1080" alt="image" src="https://github.com/user-attachments/assets/6350efd3-e54d-4d82-82e4-e821f995b48f" />
<img width="1920" height="1080" alt="image" src="https://github.com/user-attachments/assets/8882cc87-f83d-45a8-8425-813bd0ea2221" />
<img width="1920" height="1080" alt="image" src="https://github.com/user-attachments/assets/4ca1862d-f22b-447e-b0e3-4a40e6061d15" />

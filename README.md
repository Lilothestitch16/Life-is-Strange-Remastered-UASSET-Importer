# Life is Strange: Remastered – UASSET + UMAP Importer (Blender Add-on)

Imports cooked **Unreal Engine 4.23** assets from *Life is Strange: Remastered* straight into Blender – no UE editor, no intermediate FBX.

- Static and skeletal meshes (with normals and UVs)
- Skeletons, bone hierarchy and skin weights
- Materials and textures (shader approximations rebuilt from the material-instance parameters)
- Levels (`.umap`): placed meshes, foliage/instanced meshes, lights, sky, fog, volumes, reflection captures

Single file: `import_uasset_ue423.py` (Blender 2.93+, developed and tested against Blender 5.1).

---

## Installation

1. Blender → **Edit → Preferences → Add-ons → Install…** (in Blender 4.2+: the drop-down arrow → *Install from Disk…*).
2. Pick `import_uasset_ue423.zip` (or the `.py` itself) and enable **UE 4.23 .uasset Importer (Life is Strange Remastered)**.
3. The importer appears under **File → Import → Unreal Asset / Map (.uasset, .umap, UE 4.23)**.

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

- **Standalone:** select one or more `Texture2D` `.uasset` files (multi-select works), tick **Export Textures**, pick a format and import. Each texture is converted and also loaded into Blender.
- **While importing meshes/levels:** with **Export Textures** on, every texture the materials decode from a `.uasset` is also written to the export folder.
- **PNG** is lossless; **TGA** is uncompressed 32-bit (top-left origin); **DDS** keeps the game's original DXT1/DXT3/DXT5/BC5 blocks (largest mip only, no mip chain) and falls back to uncompressed BGRA for other formats.
- BC5 normal maps are written with Z reconstructed for PNG/TGA; DDS keeps the raw two-channel data. Supported source formats: DXT1/3/5, BC5, B8G8R8A8, G8 (others are skipped with a console message).

## Materials

UE's cooked materials have their node graphs stripped; only the instance parameters survive. The add-on therefore rebuilds the known Siren base materials (`MM_CharacterBody`, `MM_Skin`, `MM_SkinWithWrinkles_Hero`, hair, eye, teeth, eyelash, eye shadow…) as Principled-BSDF approximations driven by those parameters.

- **Eyes:** iris radius/scale, pupil, brightness etc. are exposed as custom properties on the material (e.g. **Pupil Scale**, neutral = 1.0) with drivers wired to the shader, so you can tweak them without opening the node tree.
- **Skin:** colour tint and texture adjustments are applied; `Base Color Saturation` is treated as a desaturation amount.
- **Outfit variants** (`MI_MaxBra01_*`): if the variant material file isn't found, the base character's material is used and the report says so. Provide the variant `MI_*` files and their textures for the exact look.
- Textures tile (UV wrap = Repeat); planar eye maps are clamped.

## Limitations

- **Approximate shaders** – skin subsurface, hair strand maps (`Tile Strand UVs`), eye caustics/iris depth and some environment weights are not reproduced.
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
| Material shows white/grey where it shouldn't | Provide the `MI_*` file and its textures; check the report for substitutions |
| Level shows axes instead of meshes | Mesh assets not under the Content folder (see the report's list) |
| Import "CANCELLED" on a `_BuiltData` file | Expected – baked lighting only |
| Too many objects in a level | Lower **Max Instances** |

Console output (Window → Toggle System Console on Windows) shows parse details.

## Notes

Reverse-engineering notes (package layout, property decoding, instance matrices, shader calibration) are in `FORMAT_NOTES.md`.

This is a community tool for personal/modding use. It is not affiliated with Square Enix, Deck Nine or Epic Games; you must supply your own legally obtained game files.

<img width="1920" height="1080" alt="image" src="https://github.com/user-attachments/assets/4ce84505-f1da-4c01-b1c6-2c2509ed1434" />
<img width="1920" height="1080" alt="image" src="https://github.com/user-attachments/assets/18c32316-ed5f-45aa-9e05-3f69f6cc2a43" />
<img width="1920" height="1080" alt="image" src="https://github.com/user-attachments/assets/a756da94-b926-4225-a8a9-5c5fbc438b17" />

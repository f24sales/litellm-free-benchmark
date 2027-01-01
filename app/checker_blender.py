"""Fixed, non-interactive Blender entry point. No project or builder scripts are run."""
from collections import Counter
import json
import math
from pathlib import Path
import sys


def changes(old, new):
    # Multiple blocks may share an origin. Match identical assets and rotations first.
    added = removed = replaced = 0
    for pos in old.keys() | new.keys():
        a, b = old.get(pos, Counter()), new.get(pos, Counter())
        lost, gained = sum((a - b).values()), sum((b - a).values())
        replaced += min(lost, gained)
        added += max(0, gained - lost)
        removed += max(0, lost - gained)
    return dict(added=added, removed=removed, replaced=replaced)


def bounds(spec):
    if "bbox" in spec:
        box = spec["bbox"]
        limits = list(zip(box["min"], box["max"], strict=True))
    else:
        plot = spec["plot"]
        limits = [(c - s / 2, c + s / 2) for c, s in zip(plot["centre_m"], plot["size_m"], strict=True)]
    if len(limits) not in (2, 3) or not all(math.isfinite(a + b) and a < b for a, b in limits):
        raise ValueError("Invalid surveyed bounds")
    return limits


def load(path):
    import bpy
    bpy.ops.wm.open_mainfile(filepath=str(path), load_ui=False, use_scripts=False)
    return bpy.context.scene


def inventory(scene, limits):
    import bpy
    from mathutils import Vector
    building = bpy.data.collections.get("BUILDING")
    members = set(building.all_objects) if building else set(scene.objects)
    blocks, corners, errors = {}, [], set()
    for obj in scene.objects:
        asset = obj.get("mcprep_block")
        # A map can contain terrain and survey meshes outside BUILDING.
        if obj not in members and not asset:
            continue
        if obj.type in ("CAMERA", "LIGHT") or (obj.type == "EMPTY" and not obj.instance_collection):
            continue
        if (obj.type != "MESH" or not asset or not obj.data.vertices or obj.modifiers
                or obj.instance_type != "NONE" or obj.hide_render):
            errors.add("Use only visible MCprep building blocks.")
            continue
        matrix = obj.matrix_world
        rotation = matrix.to_quaternion().normalized().to_matrix()
        if any(abs(matrix[i][j] - rotation[i][j]) > 1e-5 for i in range(3) for j in range(3)):
            errors.add("Replace scaled or sheared objects with unscaled blocks.")
        points = [matrix @ Vector(corner) for corner in obj.bound_box]
        if any(not (a - 0.0001 <= p[i] <= b + 0.0001)
               for p in points for i, (a, b) in enumerate(limits)):
            errors.add("Keep every building corner inside the surveyed bounds.")
        corners.extend(points)
        pos = tuple(round(v, 4) for v in matrix.translation)
        identity = (str(asset), tuple(round(v, 5) for row in rotation for v in row))
        blocks.setdefault(pos, Counter())[identity] += 1
    if not blocks:
        errors.add("Deliver a building with MCprep blocks.")
    return blocks, corners, sorted(errors)


def images(path, target, center, span):
    import bpy
    from mathutils import Vector
    source = load(path)
    # A fresh scene excludes saved cameras, lights, compositing, overlays and text.
    scene = bpy.data.scenes.new("Comparison")
    for obj in source.objects:
        if obj.type == "MESH" and obj.get("mcprep_block") and not obj.hide_render:
            scene.collection.objects.link(obj)
    scene.render.engine = "CYCLES"
    scene.cycles.samples = 4
    scene.cycles.use_denoising = False
    scene.render.resolution_x = scene.render.resolution_y = 768
    scene.render.resolution_percentage = 100
    scene.render.image_settings.file_format = "PNG"
    scene.world = bpy.data.worlds.new("Sky")
    scene.world.color = (0.65, 0.72, 0.8)
    sun = bpy.data.objects.new("Light", bpy.data.lights.new("Sun", "SUN"))
    sun.data.energy = 3
    sun.rotation_euler = (0.5, -0.5, -0.3)
    scene.collection.objects.link(sun)
    camera = bpy.data.objects.new("View", bpy.data.cameras.new("Camera"))
    scene.collection.objects.link(camera)
    scene.camera = camera
    camera.data.type = "ORTHO"
    camera.data.ortho_scale = span * 1.1
    camera.data.clip_end = 10 * span
    for index, direction in enumerate([(1, -2, 0.6), (-2, -1, 0.8), (-1, 2, 1), (0, 0, 1)]):
        offset = Vector(direction).normalized() * (2 * span)
        camera.location = center + offset
        camera.rotation_euler = (-offset).to_track_quat("-Z", "Y").to_euler()
        scene.render.filepath = str(target / f"{path.stem}-{index}.png")
        bpy.ops.render.render(scene=scene.name, write_still=True)


def main(root, output):
    from mathutils import Vector
    old, new = root / "old.blend", root / "new.blend"
    limits = bounds(json.loads((root / "spec.json").read_bytes()))
    before, previous, _ = inventory(load(old), limits) if old.exists() else ({}, [], [])
    after, current, errors = inventory(load(new), limits)
    if previous and current and not errors:
        extent = [(min(axis), max(axis)) for axis in zip(*(previous + current))]
        center = Vector([(a + b) / 2 for a, b in extent])
        span = max(1, math.sqrt(sum((a - b) ** 2 for a, b in extent)))
        for path in (old, new):
            images(path, output, center, span)
    report = dict(changed=changes(before, after), violations=errors)
    (output / "report.json").write_text(json.dumps(report))


if __name__ == "__main__":
    main(*map(Path, sys.argv[sys.argv.index("--") + 1:]))

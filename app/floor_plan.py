"""Draw a site plan from saved geometry, without running any workspace code."""
from functools import lru_cache
import math
import textwrap

from PIL import Image, ImageDraw, ImageFont

INK, ACCENT, PAPER = "#142e43", "#166892", "#fafaf6"
COLORS = ("#204861", "#98592f", "#396378", "#396378", "#385950")


def rectangle(box):
    x, y, u, v = (box[k] for k in ("x_min", "y_min", "x_max", "y_max"))
    return [(x, y), (u, y), (u, v), (x, v)]


def geometry(spec):
    plot = spec["plot"]
    cx, cy = plot["centre_m"]
    width, height = plot["size_m"]
    if not (1 <= width <= 10000 and 1 <= height <= 10000 and math.isfinite(cx + cy)):
        raise ValueError("Invalid plot dimensions")
    plan = spec.get("ground_plan") or spec.get("footprint") or {}
    volumes = plan.get("volumes") or []
    if not volumes:
        basis = spec["design_basis"]["floor_plan"]
        volumes = [{"name": "Footprint", "polygon_global_m":
                    basis.get("overall_footprint_polygon") or basis.get("footprint_poly_m")}]
    if len(volumes) > 64:
        raise ValueError("Too many volumes")
    parts = []
    for i, volume in enumerate(volumes):
        points = volume.get("polygon_global_m")
        if not points and volume.get("polygon_local_m"):
            points = [(cx + x, cy + y) for x, y in volume["polygon_local_m"]]
        if not points:
            points = rectangle(volume["footprint"])
        if not 3 <= len(points) <= 512 or any(
                not (abs(x - cx) <= width and abs(y - cy) <= height) for x, y in points):
            raise ValueError("Invalid footprint coordinates")
        area = abs(sum((x - cx) * (v - cy) - (u - cx) * (y - cy)
                       for (x, y), (u, v) in zip(points, points[1:] + points[:1]))) / 2
        if not area:
            raise ValueError("Empty footprint")
        name = " ".join(str(volume.get("name") or f"Volume {i+1}").split())[:48]
        parts.append((name, points, area))
    return cx, cy, width, height, plan, parts


@lru_cache(maxsize=32)
def font(size):
    return ImageFont.load_default(size=size * 2)


def draw(spec, candidate, output):
    cx, cy, width, height, plan, parts = geometry(spec)
    image = Image.new("RGB", (2840, 2000), PAPER)
    pen = ImageDraw.Draw(image)

    def label(x, y, text, size=16, color=INK, anchor="lm", limit=400):
        text = str(text)
        while len(text) > 1 and pen.textlength(text, font=font(size)) > limit * 2:
            text = text[:-2].rstrip() + "."
        pen.text((x * 2, y * 2), text, color, font(size), anchor=anchor)

    def line(x, y, u, v, color=INK, weight=1):
        pen.line((x*2, y*2, u*2, v*2), color, weight*2)

    # Fit the whole parcel and all building corners with a single meters-to-pixels scale.
    dx = max(width / 2, *(abs(x-cx) for _, p, _ in parts for x, _ in p))
    dy = max(height / 2, *(abs(y-cy) for _, p, _ in parts for _, y in p))
    scale = min(390 / dx, 350 / dy)

    def xy(x, y):
        return round(2*(515+(x-cx)*scale)), round(2*(510-(y-cy)*scale))

    label(52, 45, "SITE STUDIES    /    FOOTPRINTS", 16, ACCENT)
    label(52, 89, candidate.replace("_", " ").title(), 38, limit=850)
    label(1365, 85, "STAGE 0    /    GROUND PLAN", 21, INK, "rm")
    line(52, 118, 1365, 118, "#adbfbe")
    bounds = (*xy(cx-width/2, cy+height/2), *xy(cx+width/2, cy-height/2))
    pen.rectangle(bounds, "#eaf0e4")
    for section, key, fill in [
            ("garden", "lake_garden", "#cddfc7"), ("garden", "lake_terrace", "#e0d4bc"),
            ("garden", "garden_axis_path", "#fff4d7"), ("shore_access", "land_platform", "#d9c39e"),
            ("shore_access", "jetty", "#c8aa79"), ("entrance", "stoop", "#cfbfa8")]:
        box = (plan.get(section) or {}).get(key)
        if isinstance(box, dict) and all(isinstance(box.get(k), (int, float))
                                         for k in ("x_min", "y_min", "x_max", "y_max")):
            corners = rectangle(box)
            if all(abs(x-cx)*scale <= 456 and abs(y-cy)*scale <= 380 for x, y in corners):
                pen.polygon([xy(*point) for point in corners], fill, "#b2ac97")
    left, top, right, bottom = (v / 2 for v in bounds)
    step = 10 ** math.floor(math.log10(max(width, height) / 5))
    for n in range(1, math.ceil(width / step)):
        x = left + n * step * scale
        line(x, top, x, bottom, "#ccd6cb")
    for n in range(1, math.ceil(height / step)):
        y = top + n * step * scale
        line(left, y, right, y, "#ccd6cb")
    pen.rectangle(bounds, outline="#607a75", width=3)
    approach = (plan.get("entrance") or {}).get("approach")
    if isinstance(approach, dict) and approach.get("from_m") and approach.get("to_m"):
        ends = [approach[k][:2] for k in ("from_m", "to_m")]
        if all(abs(x-cx)<=width/2 and abs(y-cy)<=height/2 for x, y in ends):
            pen.line([xy(*pt) for pt in ends], "#d3c3a9", round(2*scale*min(10, approach.get("path_width_m") or 2)))
    for i, (name, points, area) in enumerate(parts):
        color = COLORS[i % len(COLORS)]
        polygon = [xy(*pt) for pt in points]
        pen.polygon(polygon, color, INK, width=3)
        xs, ys = zip(*points)
        w, h = max(xs)-min(xs), max(ys)-min(ys)
        x, y = xy((max(xs)+min(xs))/2, (max(ys)+min(ys))/2)
        # Only label the center if it lies on the drawn footprint (concave plans).
        if image.getpixel((x, y)) == tuple(bytes.fromhex(color[1:])) and min(w,h)*scale > 29:
            label(x/2, y/2, name if w*scale > 145 else f"{i+1:02}", 18, "white", "mm", w*scale-12)
        if i < 8:
            row = 323 + 60*i
            label(994, row, f"{i+1:02}", 17, color)
            label(1034, row, name, 18, limit=212)
            label(1365, row, f"{area:,.1f} sq m", 16, color, "rm")
            label(1034, row+23, f"{w:g} x {h:g} m", 15, "#506575")
    line(left, bottom+23, right, bottom+23)
    for x in (left, right):
        line(x, bottom+17, x, bottom+29)
    label(515, bottom+44, f"{width:g} m", 16, INK, "mm")
    label(right+12, 510, f"{height:g} m", 15)
    label(995, 171, "PLOT AREA", 15, ACCENT)
    label(995, 220, f"{width*height:,.0f} sq m", 42)
    label(1328, 166, "N", 19, INK, "mm")
    pen.polygon([(2656,364),(2628,466),(2656,442),(2684,466)],INK)
    line(995, 260, 1365, 260, "#adbfbe")
    label(995, 285, f"FOOTPRINTS    /    {len(parts)}", 15, ACCENT)
    if len(parts) > 8:
        label(995, 800, f"+ {len(parts)-8} more on plan")
    label(995, 842, f"Grid   {step:g} m   /   North up", 16, ACCENT)
    label(995, 872, "Concept plan. Dimensions show outer extents.", 15)
    line(52, 925, 1365, 925, "#adbfbe")
    for i, row in enumerate(textwrap.wrap(str(spec.get("attribution") or "")[:450], 178)[:3]):
        label(52, 943+i*17, row, 12, "#486072", limit=1310)
    image.save(output, "PNG")

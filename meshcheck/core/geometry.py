import bmesh
import bpy
from dataclasses import dataclass, field
from math import floor

from mathutils import Vector
from mathutils.geometry import tessellate_polygon

from ...mesh_metrics import get_evaluated_object_triangle_count
from .config import (
    _get_check_settings_signature,
    _resolve_enabled_ids,
    get_double_epsilon,
    get_long_tri_degenerate_epsilon,
    get_long_tri_ratio_threshold,
    get_missing_sharp_angle_radians,
    get_missing_sharp_skip_marked,
    get_pole_threshold,
    get_tiny_face_area_threshold,
)
from .limits import (
    MAX_FACE_PRIMITIVES,
    MAX_POINT_PRIMITIVES,
    MAX_SEGMENT_PRIMITIVES,
)
OBJECT_MEMOS = {}
MIN_DOUBLE_EPSILON = 1e-9

ALL_CHECK_IDS = frozenset(
    (
        "NGONS",
        "DOUBLES",
        "ISOLATED_VERTS",
        "LONG_TRIS",
        "TINY_FACES",
        "TRI_FACES",
        "POLES",
        "NON_MANIFOLD",
        "MISSING_SHARP",
    )
)

CHECK_COUNT_FIELDS = {
    "NGONS": "ngon_count",
    "DOUBLES": "double_vert_count",
    "ISOLATED_VERTS": "isolated_vert_count",
    "LONG_TRIS": "long_tri_count",
    "TINY_FACES": "tiny_face_count",
    "TRI_FACES": "tri_face_count",
    "POLES": "pole_count",
    "NON_MANIFOLD": "non_manifold_count",
    "MISSING_SHARP": "missing_sharp_edge_count",
}

CHECK_PAYLOAD_FIELDS = {
    "NGONS": ("ngon_faces",),
    "DOUBLES": ("double_points",),
    "ISOLATED_VERTS": ("isolated_points",),
    "LONG_TRIS": ("long_tri_segments",),
    "TINY_FACES": ("tiny_face_points",),
    "TRI_FACES": ("tri_faces",),
    "POLES": ("pole_points",),
    "NON_MANIFOLD": ("non_manifold_segments",),
    "MISSING_SHARP": ("missing_sharp_segments",),
}


def _get_check_setting_signature(check_id, context=None):
    if check_id == "DOUBLES":
        return (round(max(get_double_epsilon(context), MIN_DOUBLE_EPSILON), 12),)
    if check_id == "LONG_TRIS":
        return (
            round(get_long_tri_ratio_threshold(context), 6),
            round(get_long_tri_degenerate_epsilon(), 12),
        )
    if check_id == "TINY_FACES":
        return (round(get_tiny_face_area_threshold(context), 12),)
    if check_id == "POLES":
        return (int(get_pole_threshold(context)),)
    if check_id == "MISSING_SHARP":
        return (
            round(get_missing_sharp_angle_radians(context), 12),
            bool(get_missing_sharp_skip_marked(context)),
        )
    return ()


def _get_check_setting_signatures(check_ids, context=None):
    return {
        check_id: _get_check_setting_signature(check_id, context)
        for check_id in _resolve_enabled_ids(check_ids)
    }


def _double_bucket_key(co, epsilon):
    return (
        int(floor(co.x / epsilon)),
        int(floor(co.y / epsilon)),
        int(floor(co.z / epsilon)),
    )


def _double_neighbor_keys(key):
    x, y, z = key
    for dx in (-1, 0, 1):
        for dy in (-1, 0, 1):
            for dz in (-1, 0, 1):
                yield x + dx, y + dy, z + dz


def find_double_vertex_groups(vertices, epsilon):
    epsilon = max(float(epsilon), MIN_DOUBLE_EPSILON)
    epsilon_sq = epsilon * epsilon
    verts = list(vertices)
    if len(verts) <= 1:
        return []

    parent = list(range(len(verts)))
    involved = [False] * len(verts)
    buckets = {}

    def find(index):
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    def union(left, right):
        left_root = find(left)
        right_root = find(right)
        if left_root != right_root:
            parent[right_root] = left_root

    for index, vert in enumerate(verts):
        co = vert.co
        key = _double_bucket_key(co, epsilon)
        for neighbor_key in _double_neighbor_keys(key):
            for other_index in buckets.get(neighbor_key, ()):
                delta = co - verts[other_index].co
                if delta.length_squared <= epsilon_sq:
                    involved[index] = True
                    involved[other_index] = True
                    union(index, other_index)
        buckets.setdefault(key, []).append(index)

    groups_by_root = {}
    for index, vert in enumerate(verts):
        if involved[index]:
            groups_by_root.setdefault(find(index), []).append(vert)
    return [group for group in groups_by_root.values() if len(group) > 1]


def find_double_vertices(bm, vertices, epsilon):
    epsilon = max(float(epsilon), MIN_DOUBLE_EPSILON)
    verts = list(vertices)
    if len(verts) <= 1:
        return []

    try:
        targetmap = bmesh.ops.find_doubles(
            bm,
            verts=verts,
            dist=epsilon,
        ).get("targetmap", {})
    except (AttributeError, ReferenceError, RuntimeError, TypeError, ValueError):
        targetmap = None

    if targetmap is None:
        involved = set()
        for group in find_double_vertex_groups(verts, epsilon):
            involved.update(group)
        return [vert for vert in verts if vert in involved]

    if not targetmap:
        return []

    involved = set(targetmap.keys())
    involved.update(targetmap.values())
    return [vert for vert in verts if vert in involved]


def _get_mesh_object_state_signature(obj):
    if obj is None or getattr(obj, "data", None) is None:
        return ()

    mesh = obj.data
    try:
        vert_count = len(getattr(mesh, "vertices", ()))
        edge_count = len(getattr(mesh, "edges", ()))
        poly_count = len(getattr(mesh, "polygons", ()))
    except Exception:
        vert_count = 0
        edge_count = 0
        poly_count = 0

    return (
        int(obj.as_pointer()),
        int(mesh.as_pointer()),
        getattr(obj, "mode", ""),
        bool(getattr(mesh, "is_editmode", False)),
        vert_count,
        edge_count,
        poly_count,
    )


def _get_evaluated_triangle_signature(obj, depsgraph=None):
    if obj is None:
        return 0
    try:
        return int(get_evaluated_object_triangle_count(obj, depsgraph))
    except Exception:
        return 0


def _get_preview_metadata_signature(obj):
    mesh = getattr(obj, "data", None) if obj is not None else None
    if mesh is None:
        return ((), 0, 0)

    try:
        material_signature = tuple(
            int(material.as_pointer())
            for material in getattr(mesh, "materials", ())
            if material is not None
        )
    except Exception:
        material_signature = ()

    try:
        uv_count = len(getattr(mesh, "uv_layers", ()))
    except Exception:
        uv_count = 0

    try:
        material_slot_count = len(getattr(obj, "material_slots", ()))
    except Exception:
        material_slot_count = 0

    return material_signature, material_slot_count, uv_count


def _get_preview_object_state_signature(obj, depsgraph=None):
    return (
        _get_mesh_object_state_signature(obj)
        + (_get_evaluated_triangle_signature(obj, depsgraph),)
        + _get_preview_metadata_signature(obj)
    )


def _ensure_lookup_tables(bm):
    bm.verts.ensure_lookup_table()
    bm.edges.ensure_lookup_table()
    bm.faces.ensure_lookup_table()
    return bm


def _build_bmesh(obj, depsgraph):
    del depsgraph
    if obj is None or getattr(obj, "data", None) is None:
        return None

    if getattr(obj.data, "is_editmode", False):
        try:
            return _ensure_lookup_tables(bmesh.from_edit_mesh(obj.data).copy())
        except (AttributeError, ReferenceError, RuntimeError, ValueError):
            return None

    bm = bmesh.new()
    try:
        bm.from_mesh(obj.data)
        return _ensure_lookup_tables(bm)
    except (AttributeError, ReferenceError, RuntimeError, ValueError):
        bm.free()
        return None


def _get_edit_bmesh(obj):
    if obj is None or getattr(obj, "data", None) is None or not getattr(obj.data, "is_editmode", False):
        return None
    try:
        return _ensure_lookup_tables(bmesh.from_edit_mesh(obj.data))
    except (AttributeError, ReferenceError, RuntimeError, ValueError):
        return None


def _safe_triangles(coords):
    if len(coords) < 3:
        return []
    try:
        triangles = tessellate_polygon([coords])
        if triangles:
            return [tuple(tri) for tri in triangles]
    except Exception:
        pass
    return [(0, idx, idx + 1) for idx in range(1, len(coords) - 1)]


def _point_payload(coord, normal):
    return (tuple(coord), tuple(normal))


def _triangle_segment_payloads(a, b, c, normal):
    a_coord = tuple(a)
    b_coord = tuple(b)
    c_coord = tuple(c)
    normal_coord = tuple(normal)
    return (
        (a_coord, b_coord, normal_coord, normal_coord),
        (b_coord, c_coord, normal_coord, normal_coord),
        (c_coord, a_coord, normal_coord, normal_coord),
    )


def _is_long_triangle(a, b, c, ratio_threshold, zero_face_epsilon):
    ab = b - a
    ac = c - a
    longest_edge_sq = max(
        ab.length_squared,
        (c - b).length_squared,
        (a - c).length_squared,
    )
    area2_sq = ab.cross(ac).length_squared

    if zero_face_epsilon > 0.0:
        zero_sq = zero_face_epsilon * zero_face_epsilon
        if area2_sq <= zero_sq:
            return True
        denominator_sq = max(longest_edge_sq, zero_sq)
        if area2_sq <= zero_sq * denominator_sq:
            return True
    else:
        if area2_sq <= 0.0:
            return True
        denominator_sq = max(longest_edge_sq, 1e-60)

    if ratio_threshold <= 0.0:
        return True

    threshold_sq = ratio_threshold * ratio_threshold
    return longest_edge_sq * denominator_sq >= threshold_sq * area2_sq


def _triangle_long_ratio(a, b, c, zero_face_epsilon):
    edge_lengths = (
        (b - a).length,
        (c - b).length,
        (a - c).length,
    )
    longest_edge = max(edge_lengths)
    area2 = (b - a).cross(c - a).length
    if area2 <= zero_face_epsilon:
        return float("inf")
    denominator = zero_face_epsilon if zero_face_epsilon > 0.0 else 1e-30
    shortest_altitude = area2 / max(longest_edge, denominator)
    if shortest_altitude <= zero_face_epsilon:
        return float("inf")
    return longest_edge / shortest_altitude


@dataclass
class CheckGeometryMemo:
    object_name: str = ""
    mesh_key: int = 0
    mode_tag: str = ""
    enabled_ids: frozenset = field(default_factory=frozenset)
    detailed_ids: set = field(default_factory=set)
    check_signatures: dict = field(default_factory=dict)
    detailed: bool = True
    state_signature: tuple = field(default_factory=tuple)
    settings_signature: tuple = field(default_factory=tuple)
    tris: int = 0
    non_manifold_segments: list = field(default_factory=list)
    ngon_faces: list = field(default_factory=list)
    tri_faces: list = field(default_factory=list)
    double_points: list = field(default_factory=list)
    long_tri_segments: list = field(default_factory=list)
    tiny_face_points: list = field(default_factory=list)
    pole_points: list = field(default_factory=list)
    isolated_points: list = field(default_factory=list)
    missing_sharp_segments: list = field(default_factory=list)
    non_manifold_count: int = 0
    ngon_count: int = 0
    tri_face_count: int = 0
    double_vert_count: int = 0
    long_tri_count: int = 0
    tiny_face_count: int = 0
    pole_count: int = 0
    isolated_vert_count: int = 0
    missing_sharp_edge_count: int = 0

    @classmethod
    def from_object(cls, obj, depsgraph, enabled_ids=None, detailed=True, settings_signature=None):
        memo = cls()
        memo.refresh(
            obj,
            depsgraph,
            enabled_ids=enabled_ids,
            detailed=detailed,
            settings_signature=settings_signature,
        )
        return memo

    def refresh(self, obj, depsgraph, enabled_ids=None, detailed=True, settings_signature=None):
        check_ids = _resolve_enabled_ids(enabled_ids)
        check_signatures = (
            dict(settings_signature)
            if isinstance(settings_signature, dict)
            else _get_check_setting_signatures(check_ids, bpy.context)
        )
        mesh_key = int(obj.data.as_pointer()) if getattr(obj, "data", None) is not None else 0
        mode_tag = getattr(obj, "mode", "")
        state_signature = _get_mesh_object_state_signature(obj)
        object_changed = (
            self.mesh_key != mesh_key
            or self.mode_tag != mode_tag
            or self.state_signature != state_signature
        )

        self.object_name = obj.name
        self.mesh_key = mesh_key
        self.mode_tag = mode_tag
        self.detailed = bool(detailed)
        self.state_signature = state_signature
        self.settings_signature = _get_check_settings_signature()
        self.tris = get_evaluated_object_triangle_count(obj, depsgraph)

        if object_changed:
            self._clear_all_check_data()

        bm = _get_edit_bmesh(obj) if getattr(obj.data, "is_editmode", False) else _build_bmesh(obj, depsgraph)
        should_free_bm = bool(bm is not None and not getattr(obj.data, "is_editmode", False))
        try:
            if bm is None:
                return self

            stale_ids = self._get_stale_check_ids(
                check_ids,
                detailed=bool(detailed),
                check_signatures=check_signatures,
            )
            if stale_ids:
                self._clear_check_data(stale_ids)
                self._capture_geometry(bm, stale_ids)
                self.enabled_ids = self.enabled_ids | stale_ids
                if detailed:
                    self.detailed_ids.update(stale_ids)
                else:
                    self.detailed_ids.difference_update(stale_ids)
                for check_id in stale_ids:
                    self.check_signatures[check_id] = check_signatures.get(check_id, ())
        finally:
            if should_free_bm:
                bm.free()

        return self

    def _clear_all_check_data(self):
        self.enabled_ids = frozenset()
        self.detailed_ids.clear()
        self.check_signatures.clear()
        self._clear_check_data(ALL_CHECK_IDS)

    def _clear_check_data(self, check_ids):
        for check_id in _resolve_enabled_ids(check_ids):
            count_field = CHECK_COUNT_FIELDS.get(check_id)
            if count_field:
                setattr(self, count_field, 0)
            for payload_field in CHECK_PAYLOAD_FIELDS.get(check_id, ()):
                getattr(self, payload_field).clear()
            self.enabled_ids = self.enabled_ids - {check_id}
            self.detailed_ids.discard(check_id)
            self.check_signatures.pop(check_id, None)

    def _get_stale_check_ids(self, enabled_ids=None, detailed=True, check_signatures=None):
        expected_ids = _resolve_enabled_ids(enabled_ids)
        check_signatures = check_signatures or {}
        stale_ids = set()
        for check_id in expected_ids:
            if check_id not in self.enabled_ids:
                stale_ids.add(check_id)
                continue
            if detailed and check_id not in self.detailed_ids:
                stale_ids.add(check_id)
                continue
            if self.check_signatures.get(check_id) != check_signatures.get(check_id, ()):
                stale_ids.add(check_id)
        return frozenset(stale_ids)

    def can_satisfy(self, enabled_ids=None, detailed=True, check_signatures=None):
        expected_ids = _resolve_enabled_ids(enabled_ids)
        if not expected_ids.issubset(self.enabled_ids):
            return False
        if detailed and not expected_ids.issubset(self.detailed_ids):
            return False
        check_signatures = check_signatures or {}
        for check_id in expected_ids:
            if self.check_signatures.get(check_id) != check_signatures.get(check_id, ()):
                return False
        return True

    def is_stale(self, obj, enabled_ids=None, detailed=True, settings_signature=None):
        if obj is None or getattr(obj, "data", None) is None:
            return True
        check_signatures = (
            dict(settings_signature)
            if isinstance(settings_signature, dict)
            else _get_check_setting_signatures(enabled_ids, bpy.context)
        )
        if not self.can_satisfy(
            enabled_ids=enabled_ids,
            detailed=detailed,
            check_signatures=check_signatures,
        ):
            return True
        return (
            self.mesh_key != int(obj.data.as_pointer())
            or self.mode_tag != getattr(obj, "mode", "")
            or self.state_signature != _get_mesh_object_state_signature(obj)
            or not self.can_satisfy(
                enabled_ids=enabled_ids,
                detailed=detailed,
                check_signatures=check_signatures,
            )
        )

    def _capture_geometry(self, bm, check_ids):
        self._capture_faces(bm, check_ids)
        self._capture_verts(bm, check_ids)
        self._capture_edges(bm, check_ids)

    def _capture_faces(self, bm, check_ids):
        capture_ngons = "NGONS" in check_ids
        capture_tri_faces = "TRI_FACES" in check_ids
        capture_long_tris = "LONG_TRIS" in check_ids
        capture_tiny_faces = "TINY_FACES" in check_ids
        if not (capture_ngons or capture_tri_faces or capture_long_tris or capture_tiny_faces):
            return

        long_tri_threshold = get_long_tri_ratio_threshold(bpy.context) if capture_long_tris else None
        tiny_face_threshold = get_tiny_face_area_threshold(bpy.context) if capture_tiny_faces else None
        zero_face_epsilon = get_long_tri_degenerate_epsilon() if capture_long_tris else None

        for face in bm.faces:
            if capture_tiny_faces:
                area = face.calc_area()
                if area <= tiny_face_threshold:
                    self.tiny_face_count += 1
                    if self.detailed and len(self.tiny_face_points) < MAX_POINT_PRIMITIVES:
                        self.tiny_face_points.append(_point_payload(face.calc_center_median(), face.normal))

            if capture_ngons and len(face.verts) > 4:
                self.ngon_count += 1
                if self.detailed and len(self.ngon_faces) < MAX_FACE_PRIMITIVES:
                    verts = [tuple(vert.co) for vert in face.verts]
                    self.ngon_faces.append(
                        {
                            "verts": verts,
                            "indices": _safe_triangles(verts),
                            "normal": tuple(face.normal),
                        }
                    )

            if capture_tri_faces and len(face.verts) == 3:
                self.tri_face_count += 1
                if self.detailed and len(self.tri_faces) < MAX_FACE_PRIMITIVES:
                    verts = [tuple(vert.co) for vert in face.verts]
                    self.tri_faces.append(
                        {
                            "verts": verts,
                            "indices": _safe_triangles(verts),
                            "normal": tuple(face.normal),
                        }
                    )

            if not capture_long_tris or len(face.verts) != 3:
                continue

            a = face.verts[0].co
            b = face.verts[1].co
            c = face.verts[2].co
            if not _is_long_triangle(a, b, c, long_tri_threshold, zero_face_epsilon):
                continue

            self.long_tri_count += 1
            if not self.detailed:
                continue

            if len(self.long_tri_segments) >= MAX_SEGMENT_PRIMITIVES - 2:
                continue

            self.long_tri_segments.extend(
                _triangle_segment_payloads(a, b, c, face.normal)
            )

    def _capture_verts(self, bm, check_ids):
        capture_doubles = "DOUBLES" in check_ids
        capture_poles = "POLES" in check_ids
        capture_isolated = "ISOLATED_VERTS" in check_ids
        if not (capture_doubles or capture_poles or capture_isolated):
            return

        double_epsilon = max(get_double_epsilon(bpy.context), MIN_DOUBLE_EPSILON) if capture_doubles else None
        pole_threshold = get_pole_threshold(bpy.context) if capture_poles else None

        for vert in bm.verts:
            if capture_poles or capture_isolated:
                edge_count = len(vert.link_edges)
                if capture_poles and edge_count > pole_threshold:
                    self.pole_count += 1
                    if self.detailed and len(self.pole_points) < MAX_POINT_PRIMITIVES:
                        self.pole_points.append(_point_payload(vert.co, vert.normal))
                if capture_isolated and edge_count == 0:
                    self.isolated_vert_count += 1
                    if self.detailed and len(self.isolated_points) < MAX_POINT_PRIMITIVES:
                        self.isolated_points.append(_point_payload(vert.co, vert.normal))

        if not capture_doubles:
            return

        double_verts = find_double_vertices(bm, bm.verts, double_epsilon)
        self.double_vert_count += len(double_verts)
        if self.detailed:
            for vert in double_verts:
                if len(self.double_points) < MAX_POINT_PRIMITIVES:
                    self.double_points.append(_point_payload(vert.co, vert.normal))

    def _capture_edges(self, bm, check_ids):
        capture_non_manifold = "NON_MANIFOLD" in check_ids
        capture_missing_sharp = "MISSING_SHARP" in check_ids
        if not (capture_non_manifold or capture_missing_sharp):
            return

        threshold = get_missing_sharp_angle_radians(bpy.context) if capture_missing_sharp else None
        skip_marked = get_missing_sharp_skip_marked(bpy.context) if capture_missing_sharp else None

        for edge in bm.edges:
            if len(edge.verts) != 2:
                continue

            is_manifold = edge.is_manifold
            if capture_non_manifold and not is_manifold:
                self.non_manifold_count += 1
                if self.detailed and len(self.non_manifold_segments) < MAX_SEGMENT_PRIMITIVES:
                    self.non_manifold_segments.append(
                        (
                            tuple(edge.verts[0].co),
                            tuple(edge.verts[1].co),
                            tuple(edge.verts[0].normal),
                            tuple(edge.verts[1].normal),
                        )
                    )

            if not capture_missing_sharp or not is_manifold or len(edge.link_faces) != 2:
                continue
            if skip_marked and getattr(edge, "smooth", True) is False:
                continue
            try:
                angle = edge.calc_face_angle_signed()
            except (TypeError, ValueError, RuntimeError):
                try:
                    angle = edge.calc_face_angle()
                except (TypeError, ValueError, RuntimeError):
                    angle = 0.0
            if abs(angle) <= threshold:
                continue
            self.missing_sharp_edge_count += 1
            if self.detailed and len(self.missing_sharp_segments) < MAX_SEGMENT_PRIMITIVES:
                self.missing_sharp_segments.append(
                    (
                        tuple(edge.verts[0].co),
                        tuple(edge.verts[1].co),
                        tuple(edge.verts[0].normal),
                        tuple(edge.verts[1].normal),
                    )
                )

    def has_check_findings(self, enabled_ids=None):
        check_ids = _resolve_enabled_ids(enabled_ids)
        return any(
            getattr(self, CHECK_COUNT_FIELDS[check_id], 0)
            for check_id in check_ids
        )

    def _check_count(self, check_id, enabled_ids):
        return getattr(self, CHECK_COUNT_FIELDS[check_id], 0) if check_id in enabled_ids else 0

    def to_result_dict(self, enabled_ids=None):
        check_ids = _resolve_enabled_ids(enabled_ids)
        return {
            "object_name": self.object_name,
            "tris": self.tris,
            "ngon_count": self._check_count("NGONS", check_ids),
            "double_vert_count": self._check_count("DOUBLES", check_ids),
            "long_tri_count": self._check_count("LONG_TRIS", check_ids),
            "tiny_face_count": self._check_count("TINY_FACES", check_ids),
            "tri_face_count": self._check_count("TRI_FACES", check_ids),
            "pole_count": self._check_count("POLES", check_ids),
            "isolated_vert_count": self._check_count("ISOLATED_VERTS", check_ids),
            "non_manifold_count": self._check_count("NON_MANIFOLD", check_ids),
            "missing_sharp_edge_count": self._check_count("MISSING_SHARP", check_ids),
            "has_findings": self.has_check_findings(check_ids),
        }

    def to_overlay_payload(self, matrix_world, visible_ids=None):
        visible_ids = _resolve_enabled_ids(visible_ids)
        normal_matrix = matrix_world.to_3x3()

        def transform_normal(normal):
            try:
                return (normal_matrix @ Vector(normal)).normalized()
            except Exception:
                return Vector((0.0, 0.0, 1.0))

        def transform_points(items):
            return [
                {
                    "point": matrix_world @ Vector(coord),
                    "normal": transform_normal(normal),
                }
                for coord, normal in items
            ]

        def transform_faces(items):
            return [
                {
                    "verts": [matrix_world @ Vector(vert) for vert in face["verts"]],
                    "indices": face["indices"],
                    "normal": transform_normal(face["normal"]),
                }
                for face in items
            ]

        return {
            "ngon_faces": transform_faces(self.ngon_faces) if "NGONS" in visible_ids else [],
            "tri_faces": transform_faces(self.tri_faces) if "TRI_FACES" in visible_ids else [],
            "double_points": transform_points(self.double_points) if "DOUBLES" in visible_ids else [],
            "long_tri_segments": [
                {
                    "start": matrix_world @ Vector(start),
                    "end": matrix_world @ Vector(end),
                    "start_normal": transform_normal(start_normal),
                    "end_normal": transform_normal(end_normal),
                }
                for start, end, start_normal, end_normal in self.long_tri_segments
            ] if "LONG_TRIS" in visible_ids else [],
            "tiny_face_points": transform_points(self.tiny_face_points) if "TINY_FACES" in visible_ids else [],
            "pole_points": transform_points(self.pole_points) if "POLES" in visible_ids else [],
            "isolated_points": transform_points(self.isolated_points) if "ISOLATED_VERTS" in visible_ids else [],
            "non_manifold_segments": [
                {
                    "start": matrix_world @ Vector(start),
                    "end": matrix_world @ Vector(end),
                    "start_normal": transform_normal(start_normal),
                    "end_normal": transform_normal(end_normal),
                }
                for start, end, start_normal, end_normal in self.non_manifold_segments
            ] if "NON_MANIFOLD" in visible_ids else [],
            "missing_sharp_segments": [
                {
                    "start": matrix_world @ Vector(start),
                    "end": matrix_world @ Vector(end),
                    "start_normal": transform_normal(start_normal),
                    "end_normal": transform_normal(end_normal),
                }
                for start, end, start_normal, end_normal in self.missing_sharp_segments
            ] if "MISSING_SHARP" in visible_ids else [],
        }


def get_geometry_memo(context, obj, depsgraph=None, rebuild=True, enabled_ids=None, detailed=True):
    if obj is None:
        return None

    check_ids = _resolve_enabled_ids(enabled_ids)
    settings_signature = _get_check_setting_signatures(check_ids, context)
    memo = OBJECT_MEMOS.get(obj.name)
    if memo is not None and not memo.is_stale(
        obj,
        enabled_ids=check_ids,
        detailed=detailed,
        settings_signature=settings_signature,
    ):
        return memo

    if not rebuild:
        return None

    if depsgraph is None:
        try:
            depsgraph = context.evaluated_depsgraph_get()
        except (AttributeError, ReferenceError, RuntimeError):
            return None

    if memo is None:
        memo = CheckGeometryMemo()
        OBJECT_MEMOS[obj.name] = memo
    memo.refresh(
        obj,
        depsgraph,
        enabled_ids=check_ids,
        detailed=detailed,
        settings_signature=settings_signature,
    )
    OBJECT_MEMOS[obj.name] = memo
    return memo

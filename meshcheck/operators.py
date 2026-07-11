import bmesh
import bpy

from ..feature_flags import (
    PREVIEW_MODE,
    get_effective_analysis_mode,
    get_enabled_analysis_modes,
    is_meshcheck_enabled,
)
from ..heatmap.logic import (
    apply_heatmap,
    clear_heatmap,
    has_saved_heatmap_state,
    is_heatmap_active,
    set_preview_owner,
)
from .definitions import CHECK_DEFINITIONS, get_check_definition
from .core.config import (
    get_double_epsilon,
    get_long_tri_degenerate_epsilon,
    get_long_tri_ratio_threshold,
    get_missing_sharp_angle_radians,
    get_missing_sharp_skip_marked,
    get_pole_threshold,
    get_tiny_face_area_threshold,
)
from .core.geometry import MIN_DOUBLE_EPSILON, find_double_vertex_groups
from .core.overlay import get_edit_mode_active_check_overlay_data
from .core.results import (
    can_reuse_check_results,
    clear_check_results,
    clear_preview_results,
    get_preview_tris_values,
    refresh_active_check_result,
    refresh_edit_mode_active_check_result,
    sync_active_check_selection,
    sync_active_preview_selection,
    run_check,
    run_preview,
    sort_existing_check_results,
    sort_existing_preview_results,
    sync_preview_focus,
)
from .core.runtime import tag_check_redraw, set_meshcheck_owner

translate = bpy.app.translations.pgettext_iface


CHECK_SELECTION_MODES = {
    "NGONS": 'FACE',
    "DOUBLES": 'VERT',
    "ISOLATED_VERTS": 'VERT',
    "LONG_TRIS": 'FACE',
    "TINY_FACES": 'FACE',
    "TRI_FACES": 'FACE',
    "POLES": 'VERT',
    "NON_MANIFOLD": 'EDGE',
    "MISSING_SHARP": 'EDGE',
}

CHECK_SELECTION_INDEX_TYPES = {
    "NGONS": 'FACE',
    "DOUBLES": 'VERT',
    "ISOLATED_VERTS": 'VERT',
    "LONG_TRIS": 'FACE',
    "TINY_FACES": 'FACE',
    "TRI_FACES": 'FACE',
    "POLES": 'VERT',
    "NON_MANIFOLD": 'EDGE',
    "MISSING_SHARP": 'EDGE',
}


def _sync_meshcheck_depsgraph_handler(context):
    from .handlers import sync_depsgraph_handler_state

    sync_depsgraph_handler_state(context)


def _all_check_visibility_enabled(settings):
    return all(getattr(settings, definition["show_prop"], False) for definition in CHECK_DEFINITIONS)


def _is_sortable_check_column(settings, sort_by):
    if sort_by == 'NAME':
        return True

    definition = get_check_definition(sort_by, fallback=None)
    if definition is None:
        return False
    return getattr(settings, definition["show_prop"], False)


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


def _set_mesh_select_mode(context, select_mode):
    tool_settings = getattr(context, "tool_settings", None)
    if tool_settings is not None:
        if select_mode == 'VERT':
            tool_settings.mesh_select_mode = (True, False, False)
        elif select_mode == 'EDGE':
            tool_settings.mesh_select_mode = (False, True, False)
        else:
            tool_settings.mesh_select_mode = (False, False, True)
    try:
        bpy.ops.mesh.select_mode(type=select_mode)
    except RuntimeError:
        pass


def _clear_bmesh_selection(bm):
    for face in bm.faces:
        face.select_set(False)
    for edge in bm.edges:
        edge.select_set(False)
    for vert in bm.verts:
        vert.select_set(False)


def _edit_topology_signature_from_bmesh(bm):
    return (len(bm.verts), len(bm.edges), len(bm.faces))


def _get_cached_check_selection_indices(context, target, bm, check_id):
    payload = get_edit_mode_active_check_overlay_data(context)
    if not isinstance(payload, dict):
        return None
    if payload.get("_edit_dynamic_object") != getattr(target, "name", ""):
        return None
    if tuple(payload.get("_edit_topology_signature", ())) != _edit_topology_signature_from_bmesh(bm):
        return None

    selection_indices = payload.get("_selection_indices")
    if not isinstance(selection_indices, dict):
        return None

    indices = selection_indices.get(check_id)
    if indices is None:
        return None
    return indices


def _select_cached_indices_in_bmesh(bm, select_mode, indices):
    if select_mode == 'VERT':
        elements = bm.verts
    elif select_mode == 'EDGE':
        elements = bm.edges
    elif select_mode == 'FACE':
        elements = bm.faces
    else:
        return None

    elements.ensure_lookup_table()
    count = 0
    element_count = len(elements)
    for index in indices:
        if not isinstance(index, int):
            return None
        if index < 0 or index >= element_count:
            return None
        element = elements[index]
        if not getattr(element, "is_valid", True):
            return None
        element.select_set(True)
        count += 1
    return count


def _select_face_findings(context, bm, check_id):
    count = 0
    tiny_face_threshold = get_tiny_face_area_threshold(context) if check_id == "TINY_FACES" else None
    long_tri_threshold = get_long_tri_ratio_threshold(context) if check_id == "LONG_TRIS" else None
    zero_face_epsilon = get_long_tri_degenerate_epsilon() if check_id == "LONG_TRIS" else None

    for face in bm.faces:
        vert_count = len(face.verts)
        matched = False
        if check_id == "NGONS":
            matched = vert_count > 4
        elif check_id == "TRI_FACES":
            matched = vert_count == 3
        elif check_id == "TINY_FACES":
            matched = face.calc_area() <= tiny_face_threshold
        elif check_id == "LONG_TRIS" and vert_count == 3:
            matched = (
                _triangle_long_ratio(
                    face.verts[0].co,
                    face.verts[1].co,
                    face.verts[2].co,
                    zero_face_epsilon,
                )
                >= long_tri_threshold
            )

        if matched:
            face.select_set(True)
            count += 1

    return count


def _select_vertex_findings(context, bm, check_id):
    count = 0
    if check_id == "DOUBLES":
        double_epsilon = max(get_double_epsilon(context), MIN_DOUBLE_EPSILON)
        for verts in find_double_vertex_groups(bm.verts, double_epsilon):
            for vert in verts:
                vert.select_set(True)
                count += 1
        return count

    pole_threshold = get_pole_threshold(context) if check_id == "POLES" else None
    for vert in bm.verts:
        edge_count = len(vert.link_edges)
        matched = (
            edge_count == 0
            if check_id == "ISOLATED_VERTS"
            else check_id == "POLES" and edge_count > pole_threshold
        )
        if matched:
            vert.select_set(True)
            count += 1
    return count


def _select_edge_findings(context, bm, check_id):
    count = 0
    threshold = get_missing_sharp_angle_radians(context) if check_id == "MISSING_SHARP" else None
    skip_marked = get_missing_sharp_skip_marked(context) if check_id == "MISSING_SHARP" else None

    for edge in bm.edges:
        if len(edge.verts) != 2:
            continue

        matched = False
        is_manifold = edge.is_manifold
        if check_id == "NON_MANIFOLD":
            matched = not is_manifold
        elif check_id == "MISSING_SHARP" and is_manifold and len(edge.link_faces) == 2:
            if skip_marked and getattr(edge, "smooth", True) is False:
                continue
            try:
                angle = edge.calc_face_angle_signed()
            except (TypeError, ValueError, RuntimeError):
                try:
                    angle = edge.calc_face_angle()
                except (TypeError, ValueError, RuntimeError):
                    angle = 0.0
            matched = abs(angle) > threshold

        if matched:
            edge.select_set(True)
            count += 1

    return count


def _select_check_findings_in_bmesh(context, bm, check_id):
    if check_id in {"NGONS", "LONG_TRIS", "TINY_FACES", "TRI_FACES"}:
        return _select_face_findings(context, bm, check_id)
    if check_id in {"DOUBLES", "ISOLATED_VERTS", "POLES"}:
        return _select_vertex_findings(context, bm, check_id)
    if check_id in {"NON_MANIFOLD", "MISSING_SHARP"}:
        return _select_edge_findings(context, bm, check_id)
    return 0


def refresh_meshcheck_results(context):
    settings = getattr(getattr(context, "scene", None), "yl_omnihud_meshcheck", None)
    if settings is None:
        return 0, 0

    mode = get_effective_analysis_mode(settings)
    if mode is None:
        return 0, 0
    if settings.mode != mode:
        settings.mode = mode

    scope = settings.scope
    if mode == PREVIEW_MODE:
        checked_count, ranked_count = run_preview(context)
        if checked_count <= 0:
            clear_preview_results(context)
            if is_heatmap_active(context):
                clear_heatmap(context)
            return 0, 0

        if is_heatmap_active(context):
            heatmap_settings = getattr(context.scene, "yl_omnihud_heatmap", None)
            if heatmap_settings is not None:
                heatmap_settings.scope = scope
            if getattr(getattr(context, "area", None), "type", None) == 'VIEW_3D':
                set_preview_owner(context)
            apply_heatmap(context, scope=scope, precomputed_values=get_preview_tris_values(context))
            sync_preview_focus(context)
        return checked_count, ranked_count

    if getattr(context, "mode", "") == 'EDIT_MESH':
        checked_count = 1 if refresh_edit_mode_active_check_result(context) else 0
        problem_count = _active_check_problem_count(settings)
        if checked_count <= 0:
            clear_check_results(context)
            if settings.show_overlay:
                settings.show_overlay = False
            _sync_meshcheck_depsgraph_handler(context)
        return checked_count, problem_count

    if not getattr(settings, "check_use_object_list", False):
        checked_count = 1 if refresh_active_check_result(context, replace_results=True) else 0
        problem_count = _active_check_problem_count(settings)
        if checked_count <= 0:
            clear_check_results(context)
            if settings.show_overlay:
                settings.show_overlay = False
        _sync_meshcheck_depsgraph_handler(context)
        return checked_count, problem_count

    checked_count, problem_count = run_check(context)
    if checked_count <= 0:
        clear_check_results(context)
        if settings.show_overlay:
            settings.show_overlay = False
        _sync_meshcheck_depsgraph_handler(context)
        return 0, 0

    if settings.show_overlay and getattr(getattr(context, "area", None), "type", None) == 'VIEW_3D':
        set_meshcheck_owner(context)
    _sync_meshcheck_depsgraph_handler(context)
    return checked_count, problem_count


def _active_check_problem_count(settings):
    if settings is None or not settings.check_results:
        return 0
    index = max(0, min(settings.active_check_index, len(settings.check_results) - 1))
    return 1 if getattr(settings.check_results[index], "has_findings", False) else 0


def refresh_check_results_if_needed(context):
    scene = getattr(context, "scene", None) if context is not None else None
    settings = getattr(scene, "yl_omnihud_meshcheck", None) if scene is not None else None
    if context is None or scene is None or settings is None:
        return

    if settings.mode != 'CHECK':
        return
    if not settings.check_results and not settings.show_overlay:
        return
    if getattr(context, "mode", "") == 'EDIT_MESH':
        return

    checked_count, _problem_count = refresh_meshcheck_results(context)
    if checked_count <= 0:
        settings.show_overlay = False


class YLOMNIHUD_OT_preview_meshcheck(bpy.types.Operator):
    bl_idname = "yl_omnihud.preview_meshcheck"
    bl_label = "Toggle Analysis HUD"
    bl_description = "Enable or disable the current analysis HUD"
    bl_options = {'UNDO'}

    mode_override: bpy.props.StringProperty(default="")

    @classmethod
    def poll(cls, context):
        if context is None or getattr(context, "mode", None) not in {'OBJECT', 'EDIT_MESH'}:
            return False
        settings = getattr(getattr(context, "scene", None), "yl_omnihud_meshcheck", None)
        return settings is not None and get_effective_analysis_mode(settings) is not None

    def execute(self, context):
        settings = context.scene.yl_omnihud_meshcheck
        enabled_modes = get_enabled_analysis_modes()
        mode = self.mode_override if self.mode_override in enabled_modes else get_effective_analysis_mode(settings)
        if mode is None:
            self.report({'WARNING'}, translate("Heatmap and Check modes are disabled in Preferences"))
            return {'CANCELLED'}
        if settings.mode != mode:
            settings.mode = mode

        if not is_heatmap_active(context) and has_saved_heatmap_state(context.scene):
            clear_heatmap(context)

        scope = settings.scope

        if mode == PREVIEW_MODE:
            if getattr(context, "mode", "") != 'OBJECT':
                try:
                    bpy.ops.object.mode_set(mode='OBJECT')
                except (AttributeError, RuntimeError):
                    self.report({'WARNING'}, translate("Heatmap is available in Object Mode only"))
                    return {'CANCELLED'}
            if settings.show_overlay:
                settings.show_overlay = False
            if is_heatmap_active(context):
                clear_heatmap(context)
                _sync_meshcheck_depsgraph_handler(context)
                return {'FINISHED'}

            heatmap_settings = getattr(context.scene, "yl_omnihud_heatmap", None)
            if heatmap_settings is not None:
                heatmap_settings.scope = scope
            run_preview(context)
            set_preview_owner(context)
            count = apply_heatmap(context, scope=scope, precomputed_values=get_preview_tris_values(context))
            if count == 0:
                clear_preview_results(context)
                self.report({'WARNING'}, translate("No mesh objects found in the current scope"))
                _sync_meshcheck_depsgraph_handler(context)
                return {'CANCELLED'}
            sync_preview_focus(context)
            _sync_meshcheck_depsgraph_handler(context)
            return {'FINISHED'}

        if not is_meshcheck_enabled():
            self.report({'WARNING'}, translate("Check mode is disabled in Preferences"))
            return {'CANCELLED'}

        if settings.show_overlay and is_heatmap_active(context):
            settings.show_overlay = False
            clear_heatmap(context)
            _sync_meshcheck_depsgraph_handler(context)
            return {'FINISHED'}

        if settings.show_overlay:
            settings.show_overlay = False
            _sync_meshcheck_depsgraph_handler(context)
            return {'FINISHED'}

        if is_heatmap_active(context):
            clear_heatmap(context)
        set_meshcheck_owner(context)
        settings.show_overlay = True
        tag_check_redraw(context)

        if getattr(context, "mode", "") == 'EDIT_MESH':
            if not refresh_edit_mode_active_check_result(context):
                settings.show_overlay = False
                self.report({'WARNING'}, translate("No mesh objects found in the current scope"))
                _sync_meshcheck_depsgraph_handler(context)
                return {'CANCELLED'}
            _sync_meshcheck_depsgraph_handler(context)
            return {'FINISHED'}

        if not getattr(settings, "check_use_object_list", False):
            checked_count, _ = refresh_meshcheck_results(context)
            if checked_count <= 0:
                settings.show_overlay = False
                self.report({'WARNING'}, translate("No mesh objects found in the current scope"))
                _sync_meshcheck_depsgraph_handler(context)
                return {'CANCELLED'}
            _sync_meshcheck_depsgraph_handler(context)
            return {'FINISHED'}

        if can_reuse_check_results(context):
            sync_active_check_selection(context)
            _sync_meshcheck_depsgraph_handler(context)
            return {'FINISHED'}

        checked_count, _ = refresh_meshcheck_results(context)
        if checked_count <= 0:
            settings.show_overlay = False
            self.report({'WARNING'}, translate("No mesh objects found in the current scope"))
            _sync_meshcheck_depsgraph_handler(context)
            return {'CANCELLED'}

        _sync_meshcheck_depsgraph_handler(context)
        return {'FINISHED'}


class YLOMNIHUD_OT_sort_meshcheck_results(bpy.types.Operator):
    bl_idname = "yl_omnihud.sort_meshcheck_results"
    bl_label = "Sort Mesh Check Results"
    bl_description = "Sort the current mode results by the selected column"
    bl_options = {'INTERNAL'}

    sort_by: bpy.props.StringProperty()

    @classmethod
    def poll(cls, context):
        return getattr(context, "mode", None) == 'OBJECT'

    def execute(self, context):
        settings = context.scene.yl_omnihud_meshcheck
        mode = get_effective_analysis_mode(settings)
        if mode is None:
            return {'CANCELLED'}
        if mode == PREVIEW_MODE:
            if settings.preview_sort_by == self.sort_by:
                settings.preview_sort_descending = not settings.preview_sort_descending
            else:
                settings.preview_sort_by = self.sort_by
                settings.preview_sort_descending = True
            sort_existing_preview_results(context, activate_first=True)
            sync_active_preview_selection(context)
            sync_preview_focus(context)
        else:
            if not _is_sortable_check_column(settings, self.sort_by):
                settings.check_sort_by = 'NAME'
                settings.check_sort_descending = False
                sort_existing_check_results(context, activate_first=True)
                sync_active_check_selection(context)
                return {'FINISHED'}
            if self.sort_by == 'NAME':
                if settings.check_sort_by == self.sort_by:
                    settings.check_sort_descending = not settings.check_sort_descending
                else:
                    settings.check_sort_by = self.sort_by
                    settings.check_sort_descending = True
            else:
                if settings.check_sort_by == self.sort_by:
                    settings.check_sort_descending = not settings.check_sort_descending
                else:
                    settings.check_sort_by = self.sort_by
                    settings.check_sort_descending = True
            sort_existing_check_results(context, activate_first=True)
            sync_active_check_selection(context)
        return {'FINISHED'}


class YLOMNIHUD_OT_refresh_meshcheck_results(bpy.types.Operator):
    bl_idname = "yl_omnihud.refresh_meshcheck_results"
    bl_label = "Refresh Analysis Results"
    bl_description = "Rebuild the current preview or check results"
    bl_options = {'INTERNAL'}

    @classmethod
    def poll(cls, context):
        if context is None or getattr(context, "mode", None) not in {'OBJECT', 'EDIT_MESH'}:
            return False
        settings = getattr(getattr(context, "scene", None), "yl_omnihud_meshcheck", None)
        return settings is not None and get_effective_analysis_mode(settings) is not None

    def execute(self, context):
        settings = getattr(getattr(context, "scene", None), "yl_omnihud_meshcheck", None)
        if settings is None:
            return {'CANCELLED'}
        if get_effective_analysis_mode(settings) is None:
            self.report({'WARNING'}, translate("Heatmap and Check modes are disabled in Preferences"))
            return {'CANCELLED'}

        checked_count, _ = refresh_meshcheck_results(context)
        if checked_count <= 0:
            self.report({'WARNING'}, translate("No mesh objects found in the current scope"))
            return {'CANCELLED'}
        return {'FINISHED'}


class YLOMNIHUD_OT_select_check_findings(bpy.types.Operator):
    bl_idname = "yl_omnihud.select_check_findings"
    bl_label = "Select Check Findings"
    bl_description = "Select all mesh elements found by this check"
    bl_options = {'UNDO'}

    check_id: bpy.props.StringProperty()
    object_name: bpy.props.StringProperty()

    @classmethod
    def poll(cls, context):
        return is_meshcheck_enabled() and getattr(context, "mode", None) in {'OBJECT', 'EDIT_MESH'}

    def _target_object(self, context):
        view_layer = getattr(context, "view_layer", None)
        if view_layer is None:
            return None

        if self.object_name:
            obj = view_layer.objects.get(self.object_name)
            if obj is not None:
                return obj

        active_object = getattr(view_layer.objects, "active", None)
        if active_object is not None and getattr(active_object, "type", None) == 'MESH':
            return active_object
        return None

    def _activate_target_object(self, context, target):
        view_layer = context.view_layer
        active_object = getattr(view_layer.objects, "active", None)
        target_mesh = getattr(target, "data", None)
        if (
            getattr(context, "mode", None) == 'EDIT_MESH'
            and active_object == target
            and getattr(target_mesh, "is_editmode", False)
        ):
            return

        if getattr(context, "mode", None) != 'OBJECT':
            bpy.ops.object.mode_set(mode='OBJECT')

        for obj in view_layer.objects:
            try:
                if obj.select_get():
                    obj.select_set(False)
            except (AttributeError, ReferenceError, RuntimeError):
                pass

        view_layer.objects.active = target
        target.select_set(True)
        bpy.ops.object.mode_set(mode='EDIT')

    def execute(self, context):
        settings = getattr(getattr(context, "scene", None), "yl_omnihud_meshcheck", None)
        definition = get_check_definition(self.check_id, fallback=None)
        if settings is None or definition is None:
            return {'CANCELLED'}
        if getattr(context, "mode", None) == 'EDIT_MESH' and getattr(settings, "focused_check_id", "") == self.check_id:
            settings.focused_check_id = ""
            tag_check_redraw(context)
            return {'FINISHED'}
        if not getattr(settings, definition["show_prop"], False):
            self.report({'WARNING'}, translate("This check is disabled"))
            return {'CANCELLED'}

        target = self._target_object(context)
        if target is None or getattr(target, "type", None) != 'MESH' or getattr(target, "data", None) is None:
            self.report({'WARNING'}, translate("No mesh object found"))
            return {'CANCELLED'}

        select_mode = CHECK_SELECTION_MODES.get(self.check_id)
        if select_mode is None:
            return {'CANCELLED'}

        try:
            self._activate_target_object(context, target)
        except RuntimeError:
            self.report({'WARNING'}, translate("Could not enter Edit Mode for the target object"))
            return {'CANCELLED'}

        mesh = target.data
        try:
            bm = bmesh.from_edit_mesh(mesh)
        except (AttributeError, ReferenceError, RuntimeError, ValueError):
            self.report({'WARNING'}, translate("Could not read the target mesh"))
            return {'CANCELLED'}

        cached_indices = _get_cached_check_selection_indices(context, target, bm, self.check_id)

        _set_mesh_select_mode(context, select_mode)
        _clear_bmesh_selection(bm)
        selected_count = None
        if cached_indices is not None:
            selected_count = _select_cached_indices_in_bmesh(
                bm,
                CHECK_SELECTION_INDEX_TYPES.get(self.check_id),
                cached_indices,
            )
        if selected_count is None:
            selected_count = _select_check_findings_in_bmesh(context, bm, self.check_id)
        bm.select_flush_mode()
        bmesh.update_edit_mesh(mesh, loop_triangles=False, destructive=False)

        if selected_count <= 0:
            self.report({'WARNING'}, translate("No matching mesh elements found"))
            return {'CANCELLED'}

        settings.focused_check_id = self.check_id
        tag_check_redraw(context)
        return {'FINISHED'}


class YLOMNIHUD_OT_toggle_all_check_visibility(bpy.types.Operator):
    bl_idname = "yl_omnihud.toggle_all_check_visibility"
    bl_label = "Toggle All Check Visibility"
    bl_description = "Enable or disable all check overlays"
    bl_options = {'INTERNAL'}

    @classmethod
    def poll(cls, context):
        if context is None or getattr(context, "mode", None) not in {'OBJECT', 'EDIT_MESH'}:
            return False
        settings = getattr(getattr(context, "scene", None), "yl_omnihud_meshcheck", None)
        return bool(
            settings is not None
            and is_meshcheck_enabled()
            and settings.mode == 'CHECK'
            and settings.show_overlay
        )

    def execute(self, context):
        settings = getattr(context.scene, "yl_omnihud_meshcheck", None)
        if settings is None:
            return {'CANCELLED'}
        if not is_meshcheck_enabled():
            return {'CANCELLED'}

        settings.show_all_checks = not _all_check_visibility_enabled(settings)
        return {'FINISHED'}

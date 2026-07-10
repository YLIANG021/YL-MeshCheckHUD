import bpy
from bpy.props import BoolProperty, CollectionProperty, EnumProperty, FloatProperty, IntProperty, StringProperty

from ..feature_flags import get_effective_analysis_mode, is_heatmap_enabled, is_meshcheck_enabled
from .definitions import CHECK_DEFINITIONS
from .core.results import (
    can_reuse_check_results,
    clear_check_results,
    clear_preview_results,
    get_preview_tris_values,
    refresh_active_check_result,
    refresh_edit_mode_active_check_overlay,
    refresh_edit_mode_active_check_result,
    run_check,
    run_preview,
    sort_existing_check_results,
    sync_active_check_selection,
    sync_active_preview_selection,
    sync_preview_focus,
)
from .operators import refresh_check_results_if_needed, refresh_meshcheck_results
from .core.runtime import (
    CHECK_LIST_SYNC_KEY,
    invalidate_check_cache,
    invalidate_preview_cache,
    PREVIEW_LIST_SYNC_KEY,
    set_meshcheck_owner,
    tag_check_redraw,
)
from ..heatmap.logic import (
    apply_heatmap,
    clear_heatmap,
    is_heatmap_active,
    set_focus_object_name,
    set_preview_owner,
)
from ..overlay.core import get_prefs


EDIT_MODE_REALTIME_TRI_LIMIT_DEFAULT = 25000
DEFERRED_CHECK_THRESHOLD_UPDATE_INTERVAL = 0.15
DEFERRED_CHECK_THRESHOLD_UPDATE_STATE = {
    "dirty": False,
}


def _is_syncing(context):
    if context is None:
        return True
    scene = getattr(context, "scene", None)
    if scene is None:
        return True
    return bool(scene.get(PREVIEW_LIST_SYNC_KEY) or scene.get(CHECK_LIST_SYNC_KEY))


def _sync_meshcheck_depsgraph_handler(context):
    from .handlers import sync_depsgraph_handler_state

    sync_depsgraph_handler_state(context)


def _get_edit_mode_realtime_tri_limit():
    prefs = get_prefs()
    if prefs is None:
        return EDIT_MODE_REALTIME_TRI_LIMIT_DEFAULT
    try:
        return max(
            10000,
            min(
                100000,
                int(
                    getattr(
                        prefs,
                        "meshcheck_edit_realtime_tri_limit",
                        EDIT_MODE_REALTIME_TRI_LIMIT_DEFAULT,
                    )
                ),
            ),
        )
    except (TypeError, ValueError):
        return EDIT_MODE_REALTIME_TRI_LIMIT_DEFAULT


def _get_cached_active_tri_count(settings, active_name):
    if settings is None or not active_name:
        return 0

    for item in getattr(settings, "check_results", ()):
        if getattr(item, "object_name", "") != active_name:
            continue
        try:
            return max(0, int(getattr(item, "tris", 0)))
        except (TypeError, ValueError):
            return 0
    return 0


def _estimate_active_mesh_triangle_count(context):
    if context is None:
        return 0

    view_layer = getattr(context, "view_layer", None)
    active_object = getattr(view_layer.objects, "active", None) if view_layer is not None else None
    if active_object is None or getattr(active_object, "type", None) != 'MESH':
        return 0

    scene = getattr(context, "scene", None)
    settings = getattr(scene, "yl_omnihud_meshcheck", None) if scene is not None else None
    cached_tri_count = _get_cached_active_tri_count(settings, active_object.name)
    if cached_tri_count > 0:
        return cached_tri_count

    mesh = getattr(active_object, "data", None)
    if mesh is None:
        return 0

    loop_triangles = getattr(mesh, "loop_triangles", None)
    if loop_triangles:
        try:
            return len(loop_triangles)
        except (TypeError, AttributeError):
            pass

    try:
        poly_count = len(getattr(mesh, "polygons", ()))
    except (TypeError, AttributeError):
        return 0

    return max(0, poly_count * 2)


def _should_refresh_edit_mode_check_realtime(context):
    return _estimate_active_mesh_triangle_count(context) <= _get_edit_mode_realtime_tri_limit()


def _clear_deferred_check_threshold_update_state():
    DEFERRED_CHECK_THRESHOLD_UPDATE_STATE["dirty"] = False


def _ensure_deferred_check_threshold_update_timer():
    if not bpy.app.timers.is_registered(process_deferred_check_threshold_update):
        bpy.app.timers.register(
            process_deferred_check_threshold_update,
            first_interval=DEFERRED_CHECK_THRESHOLD_UPDATE_INTERVAL,
        )


def _queue_deferred_check_threshold_update():
    DEFERRED_CHECK_THRESHOLD_UPDATE_STATE["dirty"] = True
    _ensure_deferred_check_threshold_update_timer()


def _process_check_threshold_update(context):
    settings = getattr(getattr(context, "scene", None), "yl_omnihud_meshcheck", None) if context is not None else None
    if settings is not None:
        if (
            context is not None
            and getattr(context, "mode", "") == 'EDIT_MESH'
            and settings.mode == 'CHECK'
            and settings.show_overlay
            and _should_refresh_edit_mode_check_realtime(context)
        ):
            refresh_edit_mode_active_check_result(context)
            return
        _refresh_check_results_if_needed(settings, context)
    invalidate_check_cache(context)


def process_deferred_check_threshold_update():
    if not DEFERRED_CHECK_THRESHOLD_UPDATE_STATE["dirty"]:
        return None

    _clear_deferred_check_threshold_update_state()
    _process_check_threshold_update(bpy.context)
    if DEFERRED_CHECK_THRESHOLD_UPDATE_STATE["dirty"]:
        return DEFERRED_CHECK_THRESHOLD_UPDATE_INTERVAL
    return None


def unregister_deferred_check_threshold_update():
    if bpy.app.timers.is_registered(process_deferred_check_threshold_update):
        bpy.app.timers.unregister(process_deferred_check_threshold_update)
    _clear_deferred_check_threshold_update_state()


def _update_scope(self, context):
    if _is_syncing(context):
        return
    mode = get_effective_analysis_mode(self)
    if mode is None:
        if context is not None:
            clear_heatmap(context)
        if self.focused_check_id:
            self.focused_check_id = ""
        return
    if self.mode != mode:
        if self.focused_check_id:
            self.focused_check_id = ""
        self.mode = mode
        return
    try:
        if mode == 'PREVIEW':
            checked_count, _ranked_count = run_preview(context)
            if is_heatmap_active(context):
                heatmap_settings = getattr(context.scene, "yl_omnihud_heatmap", None)
                if heatmap_settings is not None:
                    heatmap_settings.scope = self.scope
                if checked_count > 0:
                    apply_heatmap(context, scope=self.scope, precomputed_values=get_preview_tris_values(context))
                    sync_preview_focus(context)
                else:
                    clear_heatmap(context)
                    clear_preview_results(context)
        else:
            if self.check_use_object_list:
                checked_count, _problem_count = run_check(context)
            else:
                checked_count = 1 if refresh_active_check_result(context, replace_results=True) else 0
            if checked_count == 0:
                clear_check_results(context)
                self.show_overlay = False
    finally:
        _sync_meshcheck_depsgraph_handler(context)


def _update_overlay_visibility(self, context):
    if _is_syncing(context):
        return
    if not self.show_overlay and self.focused_check_id:
        self.focused_check_id = ""
    invalidate_preview_cache(context)
    tag_check_redraw(context)
    _sync_meshcheck_depsgraph_handler(context)


def _update_mode(self, context):
    if _is_syncing(context):
        return
    mode = get_effective_analysis_mode(self)
    if mode is None:
        if context is not None:
            clear_heatmap(context)
        if self.focused_check_id:
            self.focused_check_id = ""
        if self.show_overlay:
            self.show_overlay = False
        invalidate_preview_cache(context)
        tag_check_redraw(context)
        _sync_meshcheck_depsgraph_handler(context)
        return
    if self.mode != mode:
        if self.focused_check_id:
            self.focused_check_id = ""
        self.mode = mode
        return
    if context is None:
        invalidate_preview_cache(context)
        tag_check_redraw(context)
        _sync_meshcheck_depsgraph_handler(context)
        return
    if getattr(context, "mode", "") == 'EDIT_MESH' and self.mode == 'PREVIEW':
        try:
            bpy.ops.object.mode_set(mode='OBJECT')
        except (AttributeError, RuntimeError):
            invalidate_preview_cache(context)
            tag_check_redraw(context)
            _sync_meshcheck_depsgraph_handler(context)
            return

    try:
        hud_active = is_heatmap_active(context) or self.show_overlay
        if hud_active:
            if self.mode == 'PREVIEW':
                if self.show_overlay:
                    self.show_overlay = False
                heatmap_settings = getattr(context.scene, "yl_omnihud_heatmap", None)
                if heatmap_settings is not None:
                    heatmap_settings.scope = self.scope
                set_preview_owner(context)

                if (
                    self.preview_results
                    and apply_heatmap(
                        context,
                        scope=self.scope,
                        precomputed_values=get_preview_tris_values(context),
                    ) > 0
                ):
                    sync_preview_focus(context)
                    invalidate_preview_cache(context)
                else:
                    checked_count, _ranked_count = run_preview(context)
                    if (
                        checked_count > 0
                        and apply_heatmap(
                            context,
                            scope=self.scope,
                            precomputed_values=get_preview_tris_values(context),
                        ) > 0
                    ):
                        sync_preview_focus(context)
                        invalidate_preview_cache(context)
                    else:
                        clear_heatmap(context)
                        clear_preview_results(context)
            else:
                if is_heatmap_active(context):
                    clear_heatmap(context)
                set_meshcheck_owner(context)
                if self.check_use_object_list and can_reuse_check_results(context):
                    self.show_overlay = True
                    sync_active_check_selection(context)
                    tag_check_redraw(context)
                else:
                    self.show_overlay = True
                    checked_count, _problem_count = refresh_meshcheck_results(context)
                    self.show_overlay = checked_count > 0
                    if checked_count == 0:
                        clear_check_results(context)
        else:
            invalidate_preview_cache(context)
            tag_check_redraw(context)
    finally:
        _sync_meshcheck_depsgraph_handler(context)


def _update_preview_sort(self, context):
    if _is_syncing(context):
        return
    invalidate_preview_cache(context)


def _update_check_sort(self, context):
    if _is_syncing(context):
        return
    invalidate_check_cache(context)


def _is_check_sort_visible(settings, sort_by):
    if sort_by == 'NAME':
        return True

    for definition in CHECK_DEFINITIONS:
        if definition["id"] == sort_by:
            return getattr(settings, definition["show_prop"], False)
    return False


def _ensure_valid_check_sort(settings):
    if _is_check_sort_visible(settings, settings.check_sort_by):
        return False

    settings.check_sort_by = 'NAME'
    settings.check_sort_descending = False
    return True


def _update_active_check(self, context):
    if _is_syncing(context):
        return
    tag_check_redraw(context)


def _update_focused_check(self, context):
    del self
    tag_check_redraw(context)


def _refresh_check_results_if_needed(settings, context):
    if not is_meshcheck_enabled():
        return
    if context is None or getattr(context, "mode", "") == 'EDIT_MESH':
        return
    if settings.mode != 'CHECK':
        return
    if not settings.check_results and not settings.show_overlay:
        return

    if getattr(settings, "check_use_object_list", False):
        refresh_check_results_if_needed(context)
    else:
        refresh_active_check_result(context, replace_results=True)


def _update_check_object_list(self, context):
    if _is_syncing(context):
        return
    if not is_meshcheck_enabled():
        invalidate_check_cache(context)
        return
    if context is None or self.mode != 'CHECK' or not self.show_overlay:
        invalidate_check_cache(context)
        return
    if getattr(context, "mode", "") == 'EDIT_MESH':
        refresh_edit_mode_active_check_result(context)
    else:
        checked_count, _problem_count = refresh_meshcheck_results(context)
        if checked_count == 0:
            clear_check_results(context)
            self.show_overlay = False
    invalidate_check_cache(context)


def _refresh_edit_check_results_if_needed(settings, context):
    if not is_meshcheck_enabled():
        return False
    if context is None or getattr(context, "mode", "") != 'EDIT_MESH':
        return False
    if settings.mode != 'CHECK' or not settings.show_overlay:
        return False
    return refresh_edit_mode_active_check_result(context)


def _update_check_visibility(self, context):
    if _is_syncing(context):
        return
    if not is_meshcheck_enabled():
        invalidate_check_cache(context)
        return
    if "_enabled_check_ids_snapshot" not in self:
        self["_enabled_check_ids_snapshot"] = ",".join(
            definition["id"]
            for definition in CHECK_DEFINITIONS
            if getattr(self, definition["show_prop"], False)
        )
    current_enabled_ids = {
        definition["id"]
        for definition in CHECK_DEFINITIONS
        if getattr(self, definition["show_prop"], False)
    }
    if self.focused_check_id and self.focused_check_id not in current_enabled_ids:
        self.focused_check_id = ""
    skip_batched_refresh = self.get("_skip_restore_state_update", False)
    if not skip_batched_refresh:
        self.check_visibility_restore_state = ""
    if _ensure_valid_check_sort(self):
        sort_existing_check_results(context)
    self["_enabled_check_ids_snapshot"] = ",".join(
        definition["id"]
        for definition in CHECK_DEFINITIONS
        if definition["id"] in current_enabled_ids
    )
    refreshed_edit_cache = False
    if not skip_batched_refresh:
        refreshed_edit_cache = _refresh_edit_check_results_if_needed(self, context)
        if not refreshed_edit_cache:
            _refresh_check_results_if_needed(self, context)
    invalidate_check_cache(context, edit_cache=not refreshed_edit_cache)


def _update_check_display_visibility(self, context):
    if _is_syncing(context):
        return
    if not is_meshcheck_enabled():
        invalidate_check_cache(context)
        return

    refreshed_edit_cache = False
    if context is not None and getattr(context, "mode", "") == 'EDIT_MESH':
        if self.mode == 'CHECK' and self.show_overlay:
            refreshed_edit_cache = refresh_edit_mode_active_check_overlay(context)
    invalidate_check_cache(context, edit_cache=not refreshed_edit_cache)


def _update_check_thresholds(self, context):
    del self
    if _is_syncing(context):
        return
    if not is_meshcheck_enabled():
        return
    _queue_deferred_check_threshold_update()


def _get_show_all_checks(self):
    return all(getattr(self, definition["show_prop"], False) for definition in CHECK_DEFINITIONS)


def _set_show_all_checks(self, value):
    enable_all = bool(value)
    enabled_ids = [
        definition["id"]
        for definition in CHECK_DEFINITIONS
        if getattr(self, definition["show_prop"], False)
    ]
    restore_ids = {
        check_id
        for check_id in self.check_visibility_restore_state.split(",")
        if check_id
    }

    self["_skip_restore_state_update"] = True
    try:
        if enable_all:
            if not enabled_ids and not restore_ids:
                restore_ids = {definition["id"] for definition in CHECK_DEFINITIONS}
            target_ids = restore_ids or {definition["id"] for definition in CHECK_DEFINITIONS}
            for definition in CHECK_DEFINITIONS:
                setattr(self, definition["show_prop"], definition["id"] in target_ids)
            self.check_visibility_restore_state = ""
        elif enabled_ids:
            self.check_visibility_restore_state = ",".join(enabled_ids)
            for definition in CHECK_DEFINITIONS:
                setattr(self, definition["show_prop"], False)
    finally:
        self.pop("_skip_restore_state_update", None)

    _refresh_check_results_if_needed(self, bpy.context)


def _update_active_preview_index(self, context):
    if _is_syncing(context):
        return
    if not is_heatmap_enabled():
        return
    if context is not None and is_heatmap_active(context):
        if 0 <= self.active_preview_index < len(self.preview_results):
            set_focus_object_name(context, self.preview_results[self.active_preview_index].object_name)
    sync_active_preview_selection(context)


def _update_active_check_index(self, context):
    del self
    if _is_syncing(context):
        return
    if not is_meshcheck_enabled():
        return
    sync_active_check_selection(context)


class YLOMNIHUD_PreviewResultItem(bpy.types.PropertyGroup):
    object_name: StringProperty()
    tris: IntProperty(default=0, min=0)
    material_count: IntProperty(default=0, min=0)
    material_slot_count: IntProperty(default=0, min=0)
    uv_count: IntProperty(default=0, min=0)
    ratio: FloatProperty(default=0.0, min=0.0, max=1.0)


class YLOMNIHUD_CheckResultItem(bpy.types.PropertyGroup):
    object_name: StringProperty()
    tris: IntProperty(default=0, min=0)
    ngon_count: IntProperty(default=0, min=0)
    double_vert_count: IntProperty(default=0, min=0)
    long_tri_count: IntProperty(default=0, min=0)
    tiny_face_count: IntProperty(default=0, min=0)
    tri_face_count: IntProperty(default=0, min=0)
    pole_count: IntProperty(default=0, min=0)
    isolated_vert_count: IntProperty(default=0, min=0)
    non_manifold_count: IntProperty(default=0, min=0)
    missing_sharp_edge_count: IntProperty(default=0, min=0)
    has_findings: BoolProperty(default=False)


class YLOMNIHUD_MeshCheckSettings(bpy.types.PropertyGroup):
    mode: EnumProperty(
        name="Mode",
        items=[
            ('PREVIEW', "Heatmap", "Show triangle density ranking"),
            ('CHECK', "Check", "Show mesh issue diagnostics"),
        ],
        default='PREVIEW',
        update=_update_mode,
        options={'SKIP_SAVE'},
    )
    scope: EnumProperty(
        name="Scope",
        items=[
            ('VISIBLE', "Visible", "Analyze visible mesh objects only"),
            ('SELECTED', "Selected", "Analyze selected mesh objects only"),
            ('ALL', "All", "Analyze all mesh objects in the current view layer"),
        ],
        default='VISIBLE',
        update=_update_scope,
        options={'SKIP_SAVE'},
    )
    show_overlay: BoolProperty(
        name="Show Overlay",
        default=False,
        update=_update_overlay_visibility,
        options={'SKIP_SAVE'},
    )
    check_use_xray: BoolProperty(
        name="X-Ray Check Overlay",
        description="Draw check overlay in front of mesh surfaces",
        default=False,
        update=_update_overlay_visibility,
        options={'SKIP_SAVE'},
    )
    check_use_object_list: BoolProperty(
        name="Object List",
        description="Check all objects in the current scope and show the object list",
        default=False,
        update=_update_check_object_list,
        options={'SKIP_SAVE'},
    )
    show_ngons: BoolProperty(name="Ngons", default=True, update=_update_check_visibility)
    show_doubles: BoolProperty(name="Doubles", default=True, update=_update_check_visibility)
    show_isolated_verts: BoolProperty(name="Isolated", default=True, update=_update_check_visibility)
    show_long_tris: BoolProperty(name="Needle Tris", default=True, update=_update_check_visibility)
    show_tiny_faces: BoolProperty(name="Tiny Faces", default=True, update=_update_check_visibility)
    show_tri_faces: BoolProperty(name="Triangles", default=False, update=_update_check_visibility)
    show_poles: BoolProperty(name="Poles", default=False, update=_update_check_visibility)
    show_non_manifold: BoolProperty(name="Non-manifold", default=False, update=_update_check_visibility)
    show_missing_sharp: BoolProperty(name="Sharp", default=False, update=_update_check_visibility)
    show_all_checks: BoolProperty(name="All Checks", get=_get_show_all_checks, set=_set_show_all_checks)
    check_visibility_restore_state: StringProperty(default="", options={'HIDDEN', 'SKIP_SAVE'})
    focused_check_id: StringProperty(
        name="Focused Check",
        default="",
        update=_update_focused_check,
        options={'HIDDEN', 'SKIP_SAVE'},
    )
    show_advanced: BoolProperty(name="Advanced", default=False)
    show_ngons_column: BoolProperty(name="Ngons", default=True, update=_update_check_display_visibility)
    show_doubles_column: BoolProperty(name="Doubles", default=True, update=_update_check_display_visibility)
    show_isolated_verts_column: BoolProperty(name="Isolated", default=True, update=_update_check_display_visibility)
    show_long_tris_column: BoolProperty(name="Needle Tris", default=True, update=_update_check_display_visibility)
    show_tiny_faces_column: BoolProperty(name="Tiny Faces", default=True, update=_update_check_display_visibility)
    show_tri_faces_column: BoolProperty(name="Triangles", default=True, update=_update_check_display_visibility)
    show_poles_column: BoolProperty(name="Poles", default=True, update=_update_check_display_visibility)
    show_non_manifold_column: BoolProperty(name="Non-manifold", default=True, update=_update_check_display_visibility)
    show_missing_sharp_column: BoolProperty(name="Sharp", default=True, update=_update_check_display_visibility)
    doubles_distance: FloatProperty(
        name="Doubles Distance",
        default=0.0001,
        min=1e-9,
        precision=9,
        step=0.1,
        description="Distance threshold used to group vertices as doubles",
        update=_update_check_thresholds,
    )
    long_tri_ratio_threshold: FloatProperty(
        name="Long Triangle Ratio",
        default=14.0,
        min=1.0,
        precision=2,
        step=10,
        description="Longest edge divided by shortest altitude for needle triangles",
        update=_update_check_thresholds,
    )
    tiny_face_area_threshold: FloatProperty(
        name="Tiny Face Area",
        default=1e-5,
        min=0.0,
        precision=8,
        step=0.1,
        description="Faces at or below this area are classified as dust faces",
        update=_update_check_thresholds,
    )
    pole_threshold: IntProperty(
        name="Pole Threshold",
        default=8,
        min=3,
        max=20,
        description="Vertices with more connected edges than this threshold are classified as poles",
        update=_update_check_thresholds,
    )
    missing_sharp_angle: FloatProperty(
        name="Sharp Angle",
        default=89.0,
        min=0.0,
        max=180.0,
        precision=1,
        description="Face angle threshold for sharp edges",
        update=_update_check_thresholds,
    )
    missing_sharp_skip_marked: BoolProperty(
        name="Skip Marked Sharp",
        default=False,
        description="Ignore edges already marked sharp",
        update=_update_check_thresholds,
    )
    preview_sort_by: EnumProperty(
        name="Preview Sort",
        items=[
            ('TRIS', "Tris", "Sort by triangle count"),
            ('RATIO', "Ratio", "Sort by triangle ratio"),
            ('MATS', "Mats/Slots", "Sort by material and slot count"),
            ('UVS', "UVs", "Sort by UV map count"),
            ('NAME', "Object", "Sort by object name"),
        ],
        default='TRIS',
        update=_update_preview_sort,
    )
    preview_sort_descending: BoolProperty(name="Descending", default=True, update=_update_preview_sort)
    check_sort_by: EnumProperty(
        name="Check Sort",
        items=[
            ('NGONS', "Ngons", "Sort by ngon count"),
            ('DOUBLES', "Doubles", "Sort by doubles count"),
            ('ISOLATED_VERTS', "Isolated", "Sort by isolated vertex count"),
            ('LONG_TRIS', "Needle Tris", "Sort by needle triangle count"),
            ('TINY_FACES', "Tiny Faces", "Sort by tiny face count"),
            ('TRI_FACES', "Triangles", "Sort by triangle face count"),
            ('POLES', "Poles", "Sort by pole count"),
            ('NON_MANIFOLD', "Non-manifold", "Sort by non-manifold edge count"),
            ('MISSING_SHARP', "Sharp", "Sort by sharp edge count"),
            ('NAME', "Object", "Sort by object name"),
        ],
        default='NGONS',
        update=_update_check_sort,
    )
    check_sort_descending: BoolProperty(name="Descending", default=True, update=_update_check_sort)
    preview_results: CollectionProperty(type=YLOMNIHUD_PreviewResultItem, options={'SKIP_SAVE'})
    check_results: CollectionProperty(type=YLOMNIHUD_CheckResultItem, options={'SKIP_SAVE'})
    active_preview_index: IntProperty(default=0, min=0, update=_update_active_preview_index, options={'SKIP_SAVE'})
    active_check_index: IntProperty(default=0, min=0, update=_update_active_check_index, options={'SKIP_SAVE'})

import bpy

from .draw import draw_callback_px
from .logic import (
    capture_heatmap_session_state,
    clear_heatmap,
    has_preview_refresh_signature_changed,
    is_heatmap_active,
    refresh_heatmap,
    restore_heatmap_session_state,
    _scene_pointer,
    sync_heatmap_display_for_mode,
)


DRAW_HANDLER_PIXEL = None
HEATMAP_UPDATE_INTERVAL = 0.07
SAVE_SESSION_SNAPSHOTS = {}


def refresh_active_heatmap():
    context = bpy.context
    if not context:
        return

    if not is_heatmap_active(context):
        return

    if sync_heatmap_display_for_mode(context):
        return

    if has_preview_refresh_signature_changed(context):
        refresh_heatmap(context)


def _ensure_heatmap_update_timer():
    if not bpy.app.timers.is_registered(process_heatmap_update):
        bpy.app.timers.register(
            process_heatmap_update,
            first_interval=HEATMAP_UPDATE_INTERVAL,
            persistent=True,
        )


def unregister_heatmap_update_timer():
    if bpy.app.timers.is_registered(process_heatmap_update):
        bpy.app.timers.unregister(process_heatmap_update)


def sync_heatmap_update_timer_state(context=None):
    if context is None:
        context = bpy.context

    if context is not None and is_heatmap_active(context):
        _ensure_heatmap_update_timer()
    else:
        unregister_heatmap_update_timer()


def _register_save_handlers():
    if on_save_pre not in bpy.app.handlers.save_pre:
        bpy.app.handlers.save_pre.append(on_save_pre)
    if on_save_post not in bpy.app.handlers.save_post:
        bpy.app.handlers.save_post.append(on_save_post)


def _unregister_save_handlers():
    if on_save_pre in bpy.app.handlers.save_pre:
        bpy.app.handlers.save_pre.remove(on_save_pre)
    if on_save_post in bpy.app.handlers.save_post:
        bpy.app.handlers.save_post.remove(on_save_post)
    SAVE_SESSION_SNAPSHOTS.clear()


def sync_heatmap_save_handler_state(context=None):
    if context is None:
        context = bpy.context

    if context is not None and is_heatmap_active(context):
        _register_save_handlers()
    else:
        _unregister_save_handlers()


def process_heatmap_update():
    context = bpy.context
    if context is None:
        return None

    if not is_heatmap_active(context):
        return None

    refresh_active_heatmap()
    if is_heatmap_active(context):
        return HEATMAP_UPDATE_INTERVAL
    return None


@bpy.app.handlers.persistent
def on_save_pre(dummy=None):
    del dummy
    SAVE_SESSION_SNAPSHOTS.clear()

    context = bpy.context
    snapshot = capture_heatmap_session_state(context)
    if snapshot is None:
        sync_heatmap_save_handler_state(context)
        return

    SAVE_SESSION_SNAPSHOTS[_scene_pointer(context.scene)] = snapshot
    # Keep the save callbacks until save_post restores this live session.
    clear_heatmap(context, preserve_save_handlers=True)


@bpy.app.handlers.persistent
def on_save_post(dummy=None):
    del dummy
    context = bpy.context
    scene = getattr(context, "scene", None) if context is not None else None
    if scene is not None:
        restore_heatmap_session_state(
            context,
            SAVE_SESSION_SNAPSHOTS.get(_scene_pointer(scene)),
        )
    SAVE_SESSION_SNAPSHOTS.clear()
    sync_heatmap_save_handler_state(context)


def register_handlers():
    global DRAW_HANDLER_PIXEL

    if DRAW_HANDLER_PIXEL is None:
        DRAW_HANDLER_PIXEL = bpy.types.SpaceView3D.draw_handler_add(
            draw_callback_px,
            (),
            "WINDOW",
            "POST_PIXEL",
        )

    sync_heatmap_update_timer_state()


def unregister_handlers():
    global DRAW_HANDLER_PIXEL

    if DRAW_HANDLER_PIXEL is not None:
        bpy.types.SpaceView3D.draw_handler_remove(DRAW_HANDLER_PIXEL, "WINDOW")
        DRAW_HANDLER_PIXEL = None

    unregister_heatmap_update_timer()

    _unregister_save_handlers()

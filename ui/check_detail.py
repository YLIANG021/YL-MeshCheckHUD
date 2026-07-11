import bpy

from ..i18n import pgettext
from ..meshcheck.definitions import CHECK_DEFINITIONS
from .icons import get_check_icon_fallback, get_check_icon_value

translate = bpy.app.translations.pgettext_iface


def should_draw_check_detail(context, settings):
    return (
        settings is not None
        and getattr(settings, "mode", "") == 'CHECK'
        and bool(getattr(settings, "show_overlay", False))
        and (
            getattr(context, "mode", "") == 'EDIT_MESH'
            or not getattr(settings, "check_use_object_list", False)
        )
    )


def get_check_detail_title(context, settings):
    object_name = _active_mesh_name(context)
    title = translate("Check Results")
    focused_check_id = getattr(settings, "focused_check_id", "")
    if getattr(context, "mode", "") == 'EDIT_MESH' and focused_check_id:
        for definition in CHECK_DEFINITIONS:
            if definition["id"] == focused_check_id:
                title = translate("Selected: {check_name}").format(
                    check_name=translate(definition["label"]),
                )
                break
    if not object_name:
        return title
    return f"{object_name} \N{MIDDLE DOT} {title}"


def _active_mesh_name(context):
    view_layer = getattr(context, "view_layer", None)
    active_object = getattr(view_layer.objects, "active", None) if view_layer is not None else None
    if active_object is None or getattr(active_object, "type", None) != 'MESH':
        return ""
    return active_object.name


def _find_check_result(settings, object_name):
    if not object_name:
        return None
    for item in getattr(settings, "check_results", ()):
        if getattr(item, "object_name", "") == object_name:
            return item
    return None


def _check_label(definition, settings):
    if definition["id"] == "POLES":
        return f'{translate("Poles")} > {settings.pole_threshold}'
    if definition["id"] == "MISSING_SHARP":
        return f'{pgettext("Sharp")} > {settings.missing_sharp_angle:g}\N{DEGREE SIGN}'
    return translate(definition["label"])


def _check_count(item, definition):
    try:
        return max(0, int(getattr(item, definition["count_attr"], 0)))
    except (TypeError, ValueError):
        return 0


def _draw_check_icon(row, settings, definition, enabled, dimmed=False):
    icon_value = get_check_icon_value(definition["id"], enabled, dimmed=dimmed)
    if icon_value:
        row.prop(
            settings,
            definition["show_prop"],
            text="",
            icon_value=icon_value,
            toggle=True,
            emboss=False,
        )
    else:
        row.prop(
            settings,
            definition["show_prop"],
            text="",
            icon=get_check_icon_fallback(definition["id"], enabled, dimmed=dimmed),
            toggle=True,
            emboss=False,
        )


def draw_check_detail(container, context, settings):
    object_name = _active_mesh_name(context)
    item = _find_check_result(settings, object_name)

    if item is None:
        container.label(text=translate("Enable HUD to generate results."), icon='INFO')
        return

    body = container.column(align=True)
    is_edit_mode = getattr(context, "mode", "") == 'EDIT_MESH'
    can_select_findings = getattr(context, "mode", "") in {'OBJECT', 'EDIT_MESH'}
    focused_check_id = getattr(settings, "focused_check_id", "") if is_edit_mode else ""
    visible_definitions = [
        definition
        for definition in CHECK_DEFINITIONS
        if getattr(settings, definition.get("display_prop", ""), True)
    ]

    for definition in visible_definitions:
        enabled = bool(getattr(settings, definition["show_prop"], False))
        count = _check_count(item, definition)
        is_focused = focused_check_id == definition["id"]
        is_dimmed = bool(focused_check_id and not is_focused)

        row = body.box().row(align=True)
        _draw_check_icon(row, settings, definition, enabled, dimmed=is_dimmed)

        detail_row = row.row(align=True)
        split = detail_row.split(factor=0.66, align=True)
        label_cell = split.row(align=True)
        label_cell.enabled = enabled and not is_dimmed
        label_cell.label(text=_check_label(definition, settings))

        action_cell = split.row(align=True)
        value_cell = action_cell.row(align=True)
        value_cell.enabled = enabled and not is_dimmed
        value_cell.alignment = 'RIGHT'
        value_cell.label(text=f"{count:,}" if enabled else "—")

        if not can_select_findings:
            continue

        button_cell = action_cell.row(align=True)
        button_cell.enabled = (enabled and count > 0) or is_focused
        op = button_cell.operator(
            "yl_omnihud.select_check_findings",
            text="",
            icon='RESTRICT_SELECT_OFF' if is_focused else 'RESTRICT_SELECT_ON',
            emboss=is_focused,
            depress=is_focused,
        )
        op.check_id = definition["id"]
        op.object_name = object_name

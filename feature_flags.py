import bpy


ADDON_PACKAGE = __package__
PREVIEW_MODE = "PREVIEW"
CHECK_MODE = "CHECK"


def get_prefs():
    try:
        return bpy.context.preferences.addons[ADDON_PACKAGE].preferences
    except (KeyError, AttributeError):
        return None


def is_text_hud_enabled(prefs=None):
    if prefs is None:
        prefs = get_prefs()
    return bool(getattr(prefs, "enable_display", True))


def is_heatmap_enabled(prefs=None):
    if prefs is None:
        prefs = get_prefs()
    return bool(getattr(prefs, "enable_heatmap", True))


def is_meshcheck_enabled(prefs=None):
    if prefs is None:
        prefs = get_prefs()
    return bool(getattr(prefs, "enable_meshcheck", True))


def get_enabled_analysis_modes(prefs=None):
    modes = []
    if is_heatmap_enabled(prefs):
        modes.append(PREVIEW_MODE)
    if is_meshcheck_enabled(prefs):
        modes.append(CHECK_MODE)
    return tuple(modes)


def get_effective_analysis_mode(settings, prefs=None):
    enabled_modes = get_enabled_analysis_modes(prefs)
    if not enabled_modes:
        return None

    current_mode = getattr(settings, "mode", PREVIEW_MODE)
    if current_mode in enabled_modes:
        return current_mode
    return enabled_modes[0]

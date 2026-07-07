import bpy

from ..feature_flags import get_enabled_analysis_modes, get_prefs


class YLOMNIHUD_PT_main(bpy.types.Panel):
    bl_label = "YL MeshCheckHUD"
    bl_idname = "YLOMNIHUD_PT_main"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "YL MeshCheckHUD"

    @classmethod
    def poll(cls, context):
        del context
        return bool(get_enabled_analysis_modes(get_prefs()))

    def draw(self, context):
        pass

import blf


def _get_original_blf_draw():
    draw_func = blf.draw
    owner = getattr(draw_func, "__self__", None)
    original_draw = getattr(owner, "_original_blf_draw", None)
    if callable(original_draw):
        return original_draw
    return draw_func


def draw_text(font_id, text, *args, **kwargs):
    return _get_original_blf_draw()(font_id, text, *args, **kwargs)

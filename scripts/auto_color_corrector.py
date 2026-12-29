"""Auto Color Corrector - UI and host hook. The work is in lib_acc/."""

import os
import sys
import traceback

import gradio as gr
from modules import devices, script_callbacks, scripts, scripts_postprocessing
from modules.ui_components import InputAccordion

EXTENSION_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if EXTENSION_ROOT not in sys.path:
    sys.path.insert(0, EXTENSION_ROOT)

from lib_acc.auto import correct  # noqa: E402
from lib_acc.carousel import carousel_html, parse_pick  # noqa: E402
from lib_acc.controls import (  # noqa: E402
    BY_NAME, INFOTEXT_KEY, NAMES, REPORT_KEY, coerce, from_infotext, settings, to_infotext,
)
from lib_acc.presets import CATEGORIES, DESCRIPTIONS, NOT_IN_PRESETS, PRESETS  # noqa: E402
from lib_acc.reference import reference_html  # noqa: E402
from lib_acc import extras, gpu, xyz  # noqa: E402

GUIDE = ("*Fixes only what is wrong (JPEG blocks, noise, colour cast, exposure, contrast, dull colour) "
         "and leaves a good picture alone. Runs before Optical Realism and Digital Mastering.*")

SECTIONS = [
    ("Repair", ["en_jpeg", "jpeg", "en_denoise", "denoise"]),
    ("Colour cast", ["en_wb", "wb", "keep_mood"]),
    ("Tone", ["en_levels", "levels", "en_exposure", "exposure", "en_contrast", "contrast"]),
    ("Colour strength", ["en_saturation", "saturation"]),
    ("Horizon", ["en_horizon"]),
    ("Intent", ["protect_intent"]),
]


XYZ_ATTR = "_acc_xyz"


def _register_xyz():
    xyz.register("ACC", XYZ_ATTR, [
        ("Preset", str, "preset", lambda: list(PRESETS)),
        ("Overall strength", float, "strength", None),
        ("Keep mood", float, "keep_mood", None),
        ("Fix colour cast", str, "en_wb", xyz.bools),
        ("Fix black & white points", str, "en_levels", xyz.bools),
        ("Fix exposure", str, "en_exposure", xyz.bools),
        ("Fix contrast", str, "en_contrast", xyz.bools),
        ("Fix colour strength", str, "en_saturation", xyz.bools),
        ("Fix JPEG blocking", str, "en_jpeg", xyz.bools),
        ("Fix noise", str, "en_denoise", xyz.bools),
        ("Level the horizon", str, "en_horizon", xyz.bools),
        ("Respect low-key / high-key", str, "protect_intent", xyz.bools),
    ])


# Once the scripts are loaded, before the UI is built: the X/Y/Z plot reads its
# axis list when it builds its own panel.
script_callbacks.on_before_ui(_register_xyz)


class Script(scripts.Script):
    # First of the three: correction, then the camera (Optical Realism, 150),
    # then the grade (Digital Mastering, 160).
    sorting_priority = 140

    def title(self):
        return "Auto Color Corrector"

    def show(self, is_img2img):
        return scripts.AlwaysVisible

    def ui(self, is_img2img):
        return self.panel("img2img" if is_img2img else "txt2img")

    def panel(self, tab):
        comps = {}

        def add(name):
            c = BY_NAME[name]
            eid = f"acc_{name}_{tab}"
            info = c.info or None
            if c.kind == "checkbox":
                comps[name] = gr.Checkbox(label=c.label, value=c.default, elem_id=eid, info=info)
            else:
                comps[name] = gr.Slider(label=c.label, minimum=c.minimum, maximum=c.maximum, step=c.step,
                                        value=c.default, elem_id=eid, info=info)

        # Explicit elem_ids everywhere, one set per tab, so saved ui-config
        # defaults stay bound to the right control.
        with InputAccordion(False, label="Auto Color Corrector", elem_id=f"acc_enabled_{tab}") as enabled:
            gr.Markdown(GUIDE)
            gr.HTML(carousel_html(EXTENSION_ROOT, "acc", tab, list(PRESETS), CATEGORIES, DESCRIPTIONS),
                    elem_id=f"acc_preset_car_{tab}")
            pick = gr.Textbox(value="", show_label=False, container=False, elem_id=f"acc_preset_pick_{tab}",
                              elem_classes=["acc-pick"])
            with gr.Row(equal_height=True):
                about = gr.Markdown("*Pick how much Auto may do, or Reset for the stock settings.*",
                                    elem_id=f"acc_preset_about_{tab}")
                reset = gr.Button("Reset", scale=0, min_width=100, elem_id=f"acc_reset_{tab}")
            gr.HTML(reference_html(EXTENSION_ROOT, "acc-ref", "Auto Color Corrector before and after"),
                    elem_id=f"acc_ref_{tab}")
            add("strength")
            for title, names in SECTIONS:
                gr.Markdown(f"**{title}**")
                for n in names:
                    add(n)
            with gr.Accordion("Reference image (optional)", open=False):
                reference = gr.Image(label="Match colour to this picture", type="pil", height=160,
                                     elem_id=f"acc_reference_{tab}")
                add("ref_strength")

        outputs = [comps[n] for n in NAMES]

        def apply_preset(value):
            name = parse_pick(value)
            s = PRESETS.get(name)
            if not s:
                return [gr.update() for _ in range(len(NAMES) + 1)]
            return ([gr.update(value=f"**{name}** · *{DESCRIPTIONS.get(name, '')}*")]
                    + [gr.update() if n in NOT_IN_PRESETS else gr.update(value=s[n]) for n in NAMES])

        pick.change(apply_preset, [pick], [about] + outputs)
        reset.click(lambda: [gr.update(value=""), gr.update(value="*Stock settings.*")]
                    + [gr.update() if n in NOT_IN_PRESETS else gr.update(value=v) for n, v in settings().items()],
                    [], [pick, about] + outputs)

        def field(name):
            def get(params):
                s = from_infotext(params.get(INFOTEXT_KEY, ""))
                return None if s is None else s[name]
            return get

        self.infotext_fields = [(enabled, lambda d: INFOTEXT_KEY in d)]
        self.infotext_fields += [(comps[n], field(n)) for n in NAMES]
        self.paste_field_names = [INFOTEXT_KEY]

        return [enabled, reference, *outputs]

    # After the composite, so an "only masked" inpaint is corrected as a whole
    # image instead of leaving a seam at the crop edge.
    def postprocess_image_after_composite(self, p, pp, enabled, reference, *values):
        axis = xyz.overrides(p, XYZ_ATTR)
        if not (enabled or axis) or pp.image is None:
            return
        s = settings(dict(zip(NAMES, values)))
        if axis:
            s = xyz.merged(s, axis, coerce, BY_NAME, presets=PRESETS, not_in_presets=NOT_IN_PRESETS)
        try:
            # Full-size work (blocking, noise, horizon): about 32 float copies of
            # the picture. On the GPU only if it has room, else on the CPU.
            device = gpu.pick(devices.device, gpu.image_need(pp.image, 32), "Auto Color Corrector")
            with gpu.Timer("Auto Color Corrector", device):
                result, plan = correct(pp.image, s, reference=reference, device=device)
        except Exception as exc:
            traceback.print_exc()
            print(f"[Auto Color Corrector] Error, image left untouched: {exc}")
            return
        print(f"[Auto Color Corrector] {plan.report()}")
        pp.image = result
        p.extra_generation_params[INFOTEXT_KEY] = to_infotext(s)
        p.extra_generation_params[REPORT_KEY] = plan.report()

    def postprocess(self, p, processed, *args):
        # Hand the VRAM PyTorch cached for the correction back, so the next
        # generation's model gets all of it.
        devices.torch_gc()


class AutoColorCorrectorExtras(scripts_postprocessing.ScriptPostprocessing):
    """The panel in the Extras tab, for pictures that are already made."""
    name = "Auto Color Corrector"
    # After the upscalers (1000) and face restorers (2000, 3000), and in the
    # family's own order: Auto Color Corrector, Living Skin, Optical Realism,
    # Digital Mastering. Settings > Postprocessing can reorder or hide it.
    order = 3110
    extra_only = True    # reForge: do not offer it for txt2img, which has the panel

    def ui(self):
        self.script = Script()
        return extras.controls(self.script.panel("extras"), ["enabled", "reference", *NAMES])

    def process_firstpass(self, pp, enabled=False, **args):
        if enabled:
            extras.warn_if_applied(pp.image, INFOTEXT_KEY, self.name)

    def process(self, pp, enabled=False, **args):
        if enabled:
            extras.run(self.script, pp, [enabled, *args.values()])

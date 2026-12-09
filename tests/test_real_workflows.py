"""The real H3 templates must run on the Nosana node.

`workflows/*.json` are checked against `nosana/nodes/object_info-comfyui-0.47.0.json`,
the `/object_info` captured from the real RTX 5090 deployment (ComfyUI 0.47.0). They
have not rendered on a GPU yet, but nothing here needs one: a node type, input name,
link, model file or enum value the node does not know would come back as a 400 from
`/prompt` on a paid node, and that is what this file rules out.

The node's own rules are checked too, because they cost GPU time to discover:
frame counts off H3's 17k+5 grid, a save node without sound, or a placeholder that
ShotFarm cannot fill.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from shotfarm.strategies import _RECIPE_VALUES, _ROLES
from shotfarm.workflow import fill, placeholders

ROOT = Path(__file__).resolve().parents[1]
CATALOG = ROOT / "nosana" / "nodes" / "object_info-comfyui-0.47.0.json"
WORKFLOWS = sorted((ROOT / "workflows").glob("*.json"))

_WHOLE = re.compile(r"^\{\{[A-Z_]+\}\}$")

# What ShotFarm's runner always hands to fill(): the recipe values, plus one file
# per role it uploaded. A template may only ask for placeholders in this set.
SHOTFARM_VALUES = set(_RECIPE_VALUES) | set(_ROLES)

# Realistic values, one set per template. The lengths are what the runner computes
# for a 5 s segment (124 frames), and 141 for a guided final (124 + 17).
_PROMPT = "Wide shot of a lighthouse at dusk, slow swell, gulls. Audio: wind and surf."
VALUES = {
    "image.json": {"PROMPT": _PROMPT, "SEED": 1000, "WIDTH": 1344, "HEIGHT": 768},
    "i2v.json": {"PROMPT": _PROMPT, "SEED": 1001, "SECONDS": 5, "FRAMES": 124,
                 "WIDTH": 1344, "HEIGHT": 768, "FIRST_FRAME": "shotfarm_kf_000.png"},
    "fl2v.json": {"PROMPT": _PROMPT, "SEED": 1002, "SECONDS": 5, "FRAMES": 124,
                  "WIDTH": 1344, "HEIGHT": 768, "FIRST_FRAME": "shotfarm_kf_000.png",
                  "LAST_FRAME": "shotfarm_kf_001.png"},
    "draft.json": {"PROMPT": _PROMPT, "SEED": 1003, "SECONDS": 5, "FRAMES": 124,
                   "WIDTH": 1344, "HEIGHT": 768, "FIRST_FRAME": "shotfarm_kf_000.png"},
    "draft_pinned.json": {"PROMPT": _PROMPT, "SEED": 1004, "SECONDS": 5, "FRAMES": 124,
                          "WIDTH": 1344, "HEIGHT": 768, "FIRST_FRAME": "shotfarm_kf_000.png",
                          "LAST_FRAME": "shotfarm_kf_001.png"},
    "final.json": {"PROMPT": _PROMPT, "SEED": 1005, "SECONDS": 5, "FRAMES": 141,
                   "WIDTH": 1344, "HEIGHT": 768, "GUIDE_CLIP": "shotfarm_guide_001.mp4",
                   "LAST_FRAME": "shotfarm_anchor_001.png"},
}

# Exactly what each template asks ShotFarm for. A stray placeholder is a KeyError
# on a paid run, and a missing one means a value silently fixed in the JSON.
EXPECTED = {
    "image.json": {"PROMPT", "SEED", "WIDTH", "HEIGHT"},
    "i2v.json": {"PROMPT", "SEED", "FRAMES", "WIDTH", "HEIGHT", "FIRST_FRAME"},
    "fl2v.json": {"PROMPT", "SEED", "FRAMES", "WIDTH", "HEIGHT", "FIRST_FRAME", "LAST_FRAME"},
    "draft.json": {"PROMPT", "SEED", "FRAMES", "FIRST_FRAME"},
    "draft_pinned.json": {"PROMPT", "SEED", "FRAMES", "FIRST_FRAME", "LAST_FRAME"},
    "final.json": {"PROMPT", "SEED", "FRAMES", "WIDTH", "HEIGHT", "GUIDE_CLIP", "LAST_FRAME"},
}


@pytest.fixture(scope="module")
def catalog() -> dict:
    return json.loads(CATALOG.read_text())


def _all_workflows() -> list[Path]:
    assert WORKFLOWS, "no workflow templates in workflows/"
    return WORKFLOWS


def _inputs(node: dict) -> dict[str, list]:
    """Every input name of a catalog node, required and optional."""
    return {**node["input"].get("required", {}), **node["input"].get("optional", {})}


def _spec(catalog: dict, class_type: str, name: str, inputs: dict) -> list | None:
    """The input spec for `name`, following a dynamic-combo path such as `format.codec`.

    The path goes through the option this node actually chose: `format: "mp4"` leads
    to mp4's codec, not to the mov-only one that another option happens to share.
    """
    node = catalog[class_type]
    parts = name.split(".")
    spec = _inputs(node).get(parts[0])
    path = parts[0]
    for part in parts[1:]:
        if spec is None or not _is_dynamic(spec):
            return None
        chosen = inputs.get(path)
        options = {o["key"]: o for o in spec[1].get("options", [])}
        option = options.get(chosen) if isinstance(chosen, str) else None
        spec = ({**option.get("inputs", {}).get("required", {}),
                 **option.get("inputs", {}).get("optional", {})}.get(part)
                if option else _sub_inputs(spec).get(part))
        path = f"{path}.{part}"
    return spec


def _sub_inputs(spec: list) -> dict[str, list]:
    """Every input any option of a dynamic combo can expose, so a path can be followed."""
    found: dict[str, list] = {}
    for option in spec[1].get("options", []):
        found.update({**option.get("inputs", {}).get("required", {}),
                      **option.get("inputs", {}).get("optional", {})})
    return found


def _is_dynamic(spec: list) -> bool:
    return isinstance(spec[0], str) and "DYNAMICCOMBO" in spec[0]


def _is_placeholder(value) -> bool:
    """A {{X}} value, or a string holding one: the runner replaces it, so not checked here."""
    return isinstance(value, str) and "{{" in value


def _is_link(value) -> bool:
    return (isinstance(value, list) and len(value) == 2
            and isinstance(value[0], str) and isinstance(value[1], int)
            and not isinstance(value[1], bool))


def _check_literal(spec: list, value, where: str) -> None:
    kind, extra = spec[0], spec[1] if len(spec) > 1 else {}
    if _is_dynamic(spec):
        keys = [o["key"] for o in extra.get("options", [])]
        assert value in keys, f"{where}: {value!r} is not one of {keys}"
        return
    if isinstance(kind, list):  # enum / combo
        # An upload slot lists only what was on the node at capture time, so any
        # file name ShotFarm uploads is fine there.
        if extra.get("image_upload") or extra.get("video_upload") or not kind:
            assert isinstance(value, str) and value, f"{where}: expected a file name, got {value!r}"
            return
        assert value in kind, f"{where}: {value!r} is not one of {kind}"
        return
    if kind == "INT":
        assert isinstance(value, int) and not isinstance(value, bool), f"{where}: expected INT, got {value!r}"
    elif kind == "FLOAT":
        assert isinstance(value, (int, float)) and not isinstance(value, bool), f"{where}: expected FLOAT, got {value!r}"
    elif kind == "STRING":
        assert isinstance(value, str), f"{where}: expected STRING, got {value!r}"
    elif kind == "BOOLEAN":
        assert isinstance(value, bool), f"{where}: expected BOOLEAN, got {value!r}"
    elif kind == "COMBO":
        assert isinstance(value, (str, int)), f"{where}: expected a combo value, got {value!r}"
    else:
        return  # MODEL, VAE, IMAGE...: only reachable as a link, which is checked above
    if isinstance(extra.get("min"), (int, float)):
        assert value >= extra["min"], f"{where}: {value} is below the node's min {extra['min']}"
    if isinstance(extra.get("max"), (int, float)):
        assert value <= extra["max"], f"{where}: {value} is above the node's max {extra['max']}"


def _check_workflow(catalog: dict, wf: dict, name: str) -> None:
    assert isinstance(wf, dict) and wf, f"{name}: not a node map"
    for node_id, node in wf.items():
        where = f"{name}:{node_id}"
        assert "class_type" in node, f"{where}: no class_type"
        class_type = node["class_type"]
        assert class_type in catalog, f"{where}: the node has no {class_type} (missing custom node or a typo)"
        inputs = node.get("inputs", {})
        known = _inputs(catalog[class_type])
        for input_name, value in inputs.items():
            spec = _spec(catalog, class_type, input_name, inputs)
            assert spec is not None, f"{where}: {class_type} has no input {input_name!r} (has {sorted(known)})"
            base = input_name.split(".")[0]
            if not _is_placeholder(value):
                if _is_link(value):
                    target_id, index = value
                    assert target_id in wf, f"{where}.{input_name}: links node {target_id}, which is not in the workflow"
                    target = wf[target_id]
                    outputs = catalog[target["class_type"]].get("output") or []
                    assert 0 <= index < len(outputs), (
                        f"{where}.{input_name}: node {target_id} ({target['class_type']}) has "
                        f"{len(outputs)} outputs, index {index} does not exist")
                    want, got = spec[0], outputs[index]
                    assert want == "*" or got == "*" or want == got or (
                        want == "COMBO" and got == "COMBO"), (
                        f"{where}.{input_name}: needs {want} but node {target_id}[{index}] is {got}")
                else:
                    _check_literal(spec, value, f"{where}.{input_name}")
            # A dynamic combo that carries a plain option also needs that option's
            # own required inputs ("format.codec"), which the export writes dotted.
            if _is_dynamic(spec) and isinstance(value, str):
                option = next(o for o in spec[1]["options"] if o["key"] == value)
                for req in option.get("inputs", {}).get("required", {}):
                    assert f"{base}.{req}" in inputs, (
                        f"{where}: {base} {value!r} also needs {base}.{req}")
        for req in catalog[class_type]["input"].get("required", {}):
            assert req in inputs, f"{where}: {class_type} requires {req!r}, which is not set"

    # Every output ShotFarm downloads must come from a save node, and the film must
    # keep its sound: comfy.download_first reads whatever the save node reports.
    saves = [n for n in wf.values() if catalog[n["class_type"]].get("output_node")]
    assert saves, f"{name}: no output node, so ShotFarm would download nothing"
    video_savers = [n for n in saves if n["class_type"] == "SaveVideo"]
    assert video_savers, f"{name}: no SaveVideo, so there is no mp4 to download"
    for node in video_savers:
        fmt = node["inputs"].get("format")
        if isinstance(fmt, str):
            assert fmt in ("mp4", "auto"), f"{name}: saves {fmt}, but ShotFarm wants an mp4 ({fmt})"
    for node in [n for n in wf.values() if n["class_type"] == "CreateVideo"]:
        assert "audio" in node["inputs"], f"{name}: CreateVideo has no audio, so the film would be silent"


def _filled(path: Path) -> dict:
    template = json.loads(path.read_text())
    return fill(template, VALUES[path.name])


# ------------------------------------------------------------------ structure
@pytest.mark.parametrize("path", _all_workflows(), ids=lambda p: p.name)
def test_template_is_valid_json(path):
    json.loads(path.read_text())


@pytest.mark.parametrize("path", _all_workflows(), ids=lambda p: p.name)
def test_filled_template_matches_the_node_catalog(catalog, path):
    """Node types, input names, links, output types, enums and ranges, all from /object_info."""
    _check_workflow(catalog, _filled(path), path.name)


@pytest.mark.parametrize("path", _all_workflows(), ids=lambda p: p.name)
def test_template_itself_is_well_formed(catalog, path):
    """The same checks before filling: placeholders are skipped, everything else must already be right."""
    _check_workflow(catalog, json.loads(path.read_text()), path.name)


# ---------------------------------------------------------------- placeholders
@pytest.mark.parametrize("path", _all_workflows(), ids=lambda p: p.name)
def test_fill_leaves_no_placeholder_behind(path):
    filled = _filled(path)
    left = placeholders(filled)
    assert not left, f"{path.name}: fill did not replace {sorted(left)}"
    assert "{{" not in json.dumps(filled), f"{path.name}: a placeholder survives inside a longer string"


@pytest.mark.parametrize("path", _all_workflows(), ids=lambda p: p.name)
def test_every_placeholder_is_one_shotfarm_fills(path):
    wanted = placeholders(json.loads(path.read_text()))
    assert wanted <= SHOTFARM_VALUES, (
        f"{path.name}: asks for {sorted(wanted - SHOTFARM_VALUES)}, "
        f"which the runner never provides (it gives {sorted(SHOTFARM_VALUES)})")


@pytest.mark.parametrize("path", _all_workflows(), ids=lambda p: p.name)
def test_template_asks_for_the_documented_placeholders(path):
    assert placeholders(json.loads(path.read_text())) == EXPECTED[path.name]


# ------------------------------------------------------------------ H3 rules
@pytest.mark.parametrize("path", _all_workflows(), ids=lambda p: p.name)
def test_length_is_on_the_h3_grid(path):
    """H3 snaps length to 5 + 17k frames at 24 fps; a value off the grid silently changes the film."""
    filled = _filled(path)
    for node_id, node in filled.items():
        if "length" in node["inputs"]:
            length = node["inputs"]["length"]
            assert length >= 5 and (length - 5) % 17 == 0, (
                f"{path.name}:{node_id}: length {length} is not on H3's 17k+5 grid")


def test_the_final_template_guides_the_head_and_pins_the_tail(catalog):
    """draft-then-parallel relies on a 22-frame guide with sound at 0 and the animatic frame at -1."""
    wf = json.loads((ROOT / "workflows" / "final.json").read_text())
    guides = {n["inputs"]["frame_idx"]: n for n in wf.values() if n["class_type"] == "MiniMaxH3AddGuide"}
    assert sorted(guides) == [-1, 0], "final.json must anchor exactly two frames: the head and the tail"
    head, tail = guides[0], guides[-1]
    assert "audio" in head["inputs"] and "audio_vae" in head["inputs"], "the guide clip's sound must be anchored too"
    assert "audio" not in tail["inputs"], "the tail pin is a still, not a clip"
    # The clip enters as a video, so its frames and its sound must be split out first.
    assert wf[head["inputs"]["image"][0]]["class_type"] == "GetVideoComponents"
    assert wf[head["inputs"]["audio"][0]]["class_type"] == "GetVideoComponents"
    # One latent, one conditioning chain: the tail guide builds on the head guide.
    assert tail["inputs"]["positive"] == [next(k for k, v in wf.items() if v is head), 0]
    assert head["inputs"]["positive"][0] == next(k for k, v in wf.items()
                                                 if v["class_type"] == "MiniMaxH3ImageToVideo")
    assert tail["inputs"]["latent"][0] == head["inputs"]["latent"][0]


def test_the_drafts_are_cheaper_than_the_finals():
    """A draft that renders at full size would make the animatic as expensive as the film."""
    for name in ("draft.json", "draft_pinned.json"):
        wf = json.loads((ROOT / "workflows" / name).read_text())
        node = next(n for n in wf.values() if n["class_type"] == "MiniMaxH3ImageToVideo")
        width, height = node["inputs"]["width"], node["inputs"]["height"]
        assert isinstance(width, int) and isinstance(height, int), (
            f"{name}: the draft resolution must be fixed in the JSON, not taken from the storyboard")
        assert width % 32 == 0 and height % 32 == 0, f"{name}: {width}x{height} is not a multiple of 32"
        assert width * height < 0.5 * 1344 * 768, f"{name}: {width}x{height} is not a low-res draft"
    # The final pass follows the storyboard's size, so it stays placeholders.
    final = next(n for n in json.loads((ROOT / "workflows" / "final.json").read_text()).values()
                 if n["class_type"] == "MiniMaxH3ImageToVideo")
    assert final["inputs"]["width"] == "{{WIDTH}}" and final["inputs"]["height"] == "{{HEIGHT}}"

"""Which repository is this, and what may a test take for granted?

`tests/` exists in two places. In the private operations repository it sits
beside everything it checks. On the public mirror it is copied with `src/`,
`scripts/` and a named list of documents, and NOT with the constitution, the
runbooks or the workflows (the list is `scripts/mirror_tree.sh`).

The public README says the suite can be run from the mirror. So a test that
needs a file the mirror does not carry must say so and be skipped there, with
the file named. In the private repository nothing may be skipped for that
reason: a missing file there is a failure.

The two are told apart by a file, `PRIVATE-REPO`, that only the private
repository has. Not by an environment variable (anyone can set one), and not by
one of the files the tests need (deleting it would then turn failures into
skips unnoticed). The private repository's CI checks the marker is present in
the checkout and absent from the tree built for the mirror.
"""
from __future__ import annotations

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MARKER = ROOT / "PRIVATE-REPO"


def is_private_repo() -> bool:
    return MARKER.exists()


def published_file(private_rel: str, mirror_rel: str) -> Path:
    """A file the mirror carries under ANOTHER name (`README-public.md` is its
    `README.md`; `mirror/verify.yml` is its `.github/workflows/verify.yml`).
    Returns whichever of the two this copy has, so the test runs in both places;
    if neither is here, the name this copy should have, so that reading it fails."""
    here, there = ROOT / private_rel, ROOT / mirror_rel
    if here.exists():
        return here
    if there.exists() and not is_private_repo():
        return there
    return here if is_private_repo() else there


def private_file(rel: str) -> Path:
    """The path of a file that only the private repository has.

    On a public copy, where it is absent, the calling test is skipped and the
    reason names the file. In the private repository the path is returned
    whether or not the file exists, so that reading a missing one fails."""
    path = ROOT / rel
    if not path.exists() and not is_private_repo():
        pytest.skip(f"needs {rel}, which only the private operations repository has")
    return path


# --- how GitHub Actions runs a `run:` step (register T-41, found by the PO) ---
# With no `shell:` (and no defaults.run.shell) GitHub runs the script as
# `bash -e {0}`: errexit, but NO pipefail, so `a | b` takes b's status. With
# `shell: bash` it runs `bash --noprofile --norc -eo pipefail {0}`. A test that
# runs a step's script must run it the way GitHub would, or it shares the very
# assumption it should test.
GITHUB_BASH = {None: ["bash", "-e", "-c"], "bash": ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c"]}


def workflow_steps(text: str) -> list[dict]:
    """The steps of a workflow file, in order, each as {"name", "shell",
    "run"}: the step's `shell:` value (None when absent) and its `run:` script
    (a one-line value, or a `run: |` block, dedented; None for a `uses:` step).
    Read from the text (the project has no YAML parser); the workflow tests pin
    the files, so the layout they read is fixed."""
    import re
    import textwrap
    lines = text.splitlines()
    steps, i = [], 0
    while i < len(lines):
        m = re.match(r"^(\s*)- (name|uses|run):", lines[i])
        if not m or not any(l.strip() == "steps:" for l in lines[:i]):
            i += 1
            continue
        indent = len(m.group(1))
        j = i + 1
        while j < len(lines) and (not lines[j].strip() or len(lines[j]) - len(lines[j].lstrip()) > indent):
            j += 1
        block = [lines[i].replace("- ", "  ", 1)] + lines[i + 1:j]
        step = {"name": None, "shell": None, "run": None}
        k = 0
        while k < len(block):
            km = re.match(r"^(\s*)(name|shell|run):\s*(.*)$", block[k])
            if km and len(km.group(1)) == indent + 2:
                key, value = km.group(2), km.group(3).split(" #")[0].strip()
                if key == "run" and value in ("|", "|-"):
                    body = []
                    k += 1
                    while k < len(block) and (not block[k].strip() or
                                              len(block[k]) - len(block[k].lstrip()) > indent + 2):
                        body.append(block[k])
                        k += 1
                    step["run"] = textwrap.dedent("\n".join(body)).strip("\n") + "\n"
                    continue
                step[key] = value
            k += 1
        steps.append(step)
        i = j
    return steps


def github_shell(step: dict) -> list[str]:
    """The argv GitHub runs this step's script with (the script is its last
    argument). Only bash is used in this repository's workflows."""
    if step["shell"] not in GITHUB_BASH:
        raise AssertionError(f"step {step['name']!r}: shell {step['shell']!r} is not one these tests model")
    return GITHUB_BASH[step["shell"]]


class Scalar(str):
    """A scalar as written in the workflow: its text, and its quoting style
    (None for a plain scalar, '"' or "'" for quoted ones, '|' or '>' for block
    scalars). No YAML type is ever applied to it."""
    def __new__(cls, text: str, style):
        obj = super().__new__(cls, text)
        obj.style = style
        return obj


def load_workflow(text: str) -> dict:
    """A workflow file as a tree of dicts, lists and Scalars, built from
    PyYAML's NODE graph (`yaml.compose` with `yaml.BaseLoader`, whose resolver
    has no implicit types): nothing is constructed, so no YAML 1.1 coercion
    (`yes` to True, `024` to 20, `0b1` or `1_` to 1) ever reaches a check, and
    no tag can run code. What is refused, anywhere in the file:
      - a duplicate key (PyYAML's own loaders keep the last one silently;
        GitHub rejects it);
      - any explicit tag, such as `!!int`, `!!str`, `!` or `!!python/...`:
        judged at the PARSER's event layer, where a scalar or a collection
        written without a tag has tag None (review, round 10: BaseLoader gives
        an explicit `!!str 1` the same node tag and style as a plain `1`, so a
        node-level check could not see it); the node-level check stays as a
        second guard;
      - a merge key `<<`.
    The checks then judge each scalar's TEXT and style: a bound must be a
    plain decimal without a leading zero (`plain_int`), and the dead-man
    ping's `continue-on-error` must be the plain word `true`. PyYAML is in the
    `dev` group only and is imported here, so a public copy of these tests
    collects without reading any workflow."""
    import yaml
    plain = {"tag:yaml.org,2002:str", "tag:yaml.org,2002:seq", "tag:yaml.org,2002:map"}

    def build(node):
        assert node.tag in plain, (
            f"an explicit tag {node.tag!r} at line {node.start_mark.line + 1} is refused")
        if isinstance(node, yaml.ScalarNode):
            return Scalar(node.value, node.style)
        if isinstance(node, yaml.SequenceNode):
            return [build(n) for n in node.value]
        out: dict = {}
        for key_node, value_node in node.value:
            key = build(key_node)
            assert isinstance(key, Scalar), f"a non-scalar key at line {key_node.start_mark.line + 1}"
            assert key != "<<", f"a merge key at line {key_node.start_mark.line + 1} is refused"
            assert key not in out, f"duplicate key {str(key)!r} at line {key_node.start_mark.line + 1}"
            out[key] = build(value_node)
        return out

    for event in yaml.parse(text, Loader=yaml.BaseLoader):
        if isinstance(event, (yaml.ScalarEvent, yaml.MappingStartEvent, yaml.SequenceStartEvent)):
            assert event.tag is None, (
                f"an explicit tag {event.tag!r} at line {event.start_mark.line + 1} is refused")
    root = yaml.compose(text, Loader=yaml.BaseLoader)
    assert root is not None, "an empty workflow"
    got = build(root)
    assert isinstance(got, dict) and isinstance(got.get("jobs"), dict), "no `jobs` mapping"
    return got


def plain_int(value) -> int:
    """A bound as Actions reads it: a PLAIN scalar of decimal digits with no
    leading zero. Anything else (quoted, a block, `010`, `0b1`, `1_`, `1.0`,
    `true`, an expression, a missing value) is refused."""
    import re
    assert isinstance(value, Scalar) and value.style is None, f"not a plain scalar: {value!r}"
    assert re.fullmatch(r"[1-9][0-9]*", value), f"not a plain decimal: {str(value)!r}"
    return int(value)


def job_bounds(text: str, job: str) -> tuple[object, list[tuple[str, object]]]:
    """(the job's `timeout-minutes`, [(each step's label, its own
    `timeout-minutes`, or None when it has none)]), from the parsed node tree:
    what GitHub will run, whatever the layout or quoting. Values come back as
    Scalars; the caller judges them with plain_int and the pinned lists."""
    spec = load_workflow(text)["jobs"][job]
    assert isinstance(spec, dict), f"job {job!r} is not a mapping"
    steps = spec.get("steps")
    assert isinstance(steps, list) and steps and all(isinstance(st, dict) for st in steps), (
        f"job {job!r} has no list of step mappings")
    def label(st: dict) -> str:
        return str(st.get("name") or st.get("uses") or st.get("run") or "?")[:80]
    return spec.get("timeout-minutes"), [(label(st), st.get("timeout-minutes")) for st in steps]


def key_paths(node, key: str, path: str = "") -> list[str]:
    """Every place in a parsed workflow where a mapping holds `key`."""
    found = []
    if isinstance(node, dict):
        for k, v in node.items():
            here = f"{path}/{k}"
            if k == key:
                found.append(here)
            found += key_paths(v, key, here)
    elif isinstance(node, list):
        for n, v in enumerate(node):
            found += key_paths(v, key, f"{path}[{n}]")
    return found

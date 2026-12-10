# Copyright 2026 EngFlow Inc.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Extract a CanonicalModel from `bazel aquery --output=jsonproto`.

aquery is the Bazel-side counterpart to the CMake File API: it exposes the
actual actions the build would run -- CppCompile/ObjcCompile actions (one per
TU, with the full argv) AND CppLink/CppArchive actions (the link closure).
compile commands alone would miss the link half, so we use aquery. ObjcCompile
is Bazel's mnemonic for .m/.mm sources compiled via objc_library -- CMake's
File API has no such distinction (it reports those under CppCompile too), so
both must map to the same neutral compile bucket here or objc_library sources
silently vanish from the Bazel model.

Usage:
    bazel aquery 'mnemonic("CppCompile|ObjcCompile|CppLink|CppArchive", //...)' \
        --features=-compiler_param_file --features=-linker_param_file \
        --output=jsonproto > aquery.json
    python3 extract_bazel.py aquery.json <repo_root> model.bazel.json

The jsonproto shape (ActionGraphContainer):
    { "artifacts": [{id, pathFragmentId}], "actions": [{mnemonic, arguments[],
      targetId, outputIds[]}], "targets": [{id, label}], "pathFragments": [...] }
We reconstruct artifact paths from pathFragments, map actions -> targets, and
store each action's RAW ARGV as an Action. Interpretation (argv -> TUs / link
flags / inferred deps) is the differ's job (reconstruct.py); the extractor only
records the faithful action graph plus the kind/role annotations it can resolve.
"""

from __future__ import annotations

import json
import os
import sys
from typing import Dict, Iterable, List, Optional

from model import (Action, BuildSystem, CanonicalModel, Target, TargetKind,
                   TargetRole)
from serialize import dump_model

_COMPILE = {"CppCompile", "ObjcCompile"}
_LINK = {"CppLink", "CppArchive"}
# Bazel Java compile. (Turbine = header/ijar compile, JavaSourceJar = packaging:
# both Bazel-specific, not real compilations -- skipped, like C++ header
# processing.) Mapped to the neutral 'JavaCompile' mnemonic the differ groups on.
_JAVAC = {"Javac"}
# Custom TS rule mnemonic emitted by any2bazel/bazel/rules/ts_program.bzl.
_TSPROGRAM = {"TsProgram"}

# Infer target kind from the link ACTION, not just the output extension.
# Mnemonic is authoritative for archives: CppArchive always produces a static
# library, whatever the archive extension (.a on Linux, .lo thin-archive on
# macOS/clang, .lib on Windows). Only for CppLink do we inspect the output to
# tell a shared library from an executable.
def _kind_from_link(mnemonic: str, path: str) -> TargetKind:
    if mnemonic == "CppArchive":
        return TargetKind.STATIC
    if path.endswith(".a") or path.endswith(".lo") or path.endswith(".lib"):
        return TargetKind.STATIC
    if (path.endswith(".so") or path.endswith(".dylib") or ".so." in path
            or path.endswith(".dll")):
        return TargetKind.SHARED
    return TargetKind.EXECUTABLE


def _build_path_index(container: dict) -> Dict[int, str]:
    """Reconstruct full paths from the pathFragments linked list."""
    frags = {pf["id"]: pf for pf in container.get("pathFragments", [])}

    cache: Dict[int, str] = {}

    def resolve(fid: int) -> str:
        if fid in cache:
            return cache[fid]
        pf = frags[fid]
        parent = pf.get("parentId")
        label = pf.get("label", "")
        path = os.path.join(resolve(parent), label) if parent else label
        cache[fid] = path
        return path

    artifacts: Dict[int, str] = {}
    for a in container.get("artifacts", []):
        artifacts[a["id"]] = resolve(a["pathFragmentId"])
    return artifacts


def _label_index(container: dict) -> Dict[int, str]:
    return {t["id"]: t["label"] for t in container.get("targets", [])}


def _label_to_name(label: str) -> str:
    """Full-label-derived name, e.g. //absl/log:flags -> 'absl/log:flags'.

    Must NOT reduce to the bare target name: deep package trees reuse names
    across packages (//absl/log:flags vs //absl/log/internal:flags), and
    collapsing to 'flags' would merge two distinct targets into one corrupt
    entry. Library comparison keys on source path (names are irrelevant there);
    executable alignment with CMake names is handled via target_map.
    """
    return label[2:] if label.startswith("//") else label


_HEADER_PROCESSING_MARKERS = ("-xc++-header", "-fsyntax-only")
_REAL_SOURCE_EXTS = (".cc", ".cpp", ".cxx", ".c", ".C", ".m", ".mm")


def _is_real_compile(args) -> bool:
    """A compile action that produces an object from a real source (not a Bazel
    header self-containment check). Used only for ROLE classification here; the
    differ re-derives the same judgment when reconstructing TUs."""
    if any(m in args for m in _HEADER_PROCESSING_MARKERS):
        return False
    for i, a in enumerate(args):
        if a == "-c" and i + 1 < len(args) and args[i + 1].endswith(_REAL_SOURCE_EXTS):
            return True
    return any(a.endswith(_REAL_SOURCE_EXTS) for a in args)


class DepsetResolver:
    """Resolves an action's `inputDepSetIds` to its leaf artifact IDs.

    Bazel aquery represents an action's input closure as a DAG of depSets
    (`directArtifactIds` + `transitiveDepSetIds`), heavily shared between
    actions. Two properties of that DAG make the obvious implementation
    unusable, and both were learned the hard way on cloudflare/workerd, whose
    //src/... graph has 722 C++ actions over 2052 depSets:

    * **It is a DAG, not a tree.** A depSet reachable by k distinct paths gets
      visited k times, so concatenating child results counts *paths*, not
      *nodes*. On workerd (2052 depSets) that reached 349M artifact IDs and
      2.7GB RSS before the OOM killer; the deduplicated closure of the whole
      graph is 5.6M IDs, and the largest single closure is 13k.
    * **Only a couple of actions ever need it.** Just the TS path consumes
      input closures. Eagerly indexing all depSets did the work for every one
      of them (all of it discarded on a project with no TS actions at all).

    So: walk the DAG on demand with a visited set (linear in nodes+edges, no
    revisits), and don't memoize whole closures -- the overlap between closures
    is exactly what made materializing them expensive. `resolve()` is called
    once per consuming action, which is a handful of times per build.
    """

    def __init__(self, container: dict):
        self._dsets = {d["id"]: d for d in container.get("depSetOfFiles", [])}

    def resolve(self, dsids: Iterable[int]) -> List[int]:
        """Leaf artifact IDs of the union of `dsids`, deduped, first-seen order.

        Order is deterministic (so model output is reproducible) but carries no
        meaning -- callers key artifacts by path, not position.
        """
        out: Dict[int, None] = {}       # ordered set
        seen: set = set()
        stack = list(dsids)
        while stack:
            did = stack.pop()
            if did in seen:
                continue
            seen.add(did)
            d = self._dsets.get(did)
            if d is None:
                continue
            for aid in d.get("directArtifactIds", []):
                out[aid] = None
            stack.extend(d.get("transitiveDepSetIds", []))
        return list(out)


def _out_dir_from_args(args) -> str:
    """Recover the `--outDir <path>` value from a TsProgram action's argv.

    We want a repo-relative outDir so per-file output paths align with the
    npm side. Bazel's action passes `--outDir bazel-out/<config>/bin/out-build`;
    we strip the bazel-out prefix to leave `out-build`, which is what the
    npm build calls its equivalent directory.
    """
    it = iter(args)
    for a in it:
        if a == "--outDir":
            v = next(it, "")
            # bazel-out/k8-fastbuild/bin/out-build -> out-build
            marker = "/bin/"
            i = v.find(marker)
            if i >= 0:
                return v[i + len(marker):]
            return v
        if a.startswith("--outDir="):
            v = a.split("=", 1)[1]
            marker = "/bin/"
            i = v.find(marker)
            if i >= 0:
                return v[i + len(marker):]
            return v
    return "out-build"


def _ts_output_paths(src_relpath: str, out_dir: str) -> List[str]:
    """Compute expected tsc outputs for a .ts source.

    The npm side is instrumented per file (one TsCompile action per source).
    Bazel runs tsc as ONE action producing an opaque output directory, so
    aquery doesn't reveal per-file outputs. We derive them: `src/<rel>.ts`
    with outDir `out-build` produces `out-build/<rel>.js` and
    `out-build/<rel>.js.map`. This makes the two build systems' models
    per-file diffable.
    """
    # src/tsconfig.json emits into outDir, stripping the tsconfig's own root
    # ("src" here) from each source's path. The action passes --outDir=<out>.
    rel = src_relpath
    if rel.startswith("src/"):
        rel = rel[len("src/"):]
    if rel.endswith(".ts") and not rel.endswith(".d.ts"):
        stem = rel[:-3]
        return [f"{out_dir}/{stem}.js", f"{out_dir}/{stem}.js.map"]
    return []


def _extract_ts_program(action: dict, out_dir: str,
                        artifacts: Dict[int, str],
                        depsets: DepsetResolver) -> List[Action]:
    """Split one TsProgram action into per-source TsCompile actions.

    Mirrors the npm side's `<tscompile>` structure (per-file). Only .ts inputs
    under src/ that emit .js are considered; type-only .d.ts inputs and
    node_modules/type_deps inputs are filtered out.
    """
    actions: List[Action] = []
    for aid in depsets.resolve(action.get("inputDepSetIds", [])):
        path = artifacts.get(aid, "")
        if not path.startswith("src/") or not path.endswith(".ts"):
            continue
        if path.endswith(".d.ts"):
            continue
        outs = _ts_output_paths(path, out_dir)
        if not outs:
            continue
        actions.append(Action(
            mnemonic="TsCompile",
            arguments=(),
            inputs=(path,),
            outputs=tuple(outs),
        ))
    return actions


class HiddenArguments(ValueError):
    """C/C++ actions whose aquery `arguments` name a param file (`@….params`)
    in place of the flags. aquery does not expand such an entry, and the file
    is written only by a build, so it is absent or stale: nothing here can be
    compared, and a model built from it would be missing every flag."""


def _param_file_args(args) -> List[str]:
    return [a for a in args if a.startswith("@") and a.endswith(".params")]


def extract(aquery_path: str, repo_root: str) -> CanonicalModel:
    with open(aquery_path) as f:
        container = json.load(f)

    artifacts = _build_path_index(container)
    labels = _label_index(container)
    depsets = DepsetResolver(container)

    model = CanonicalModel(build_system=BuildSystem.BAZEL, repo_root=repo_root)
    by_target: Dict[str, Target] = {}

    def target_for(label_name: str, kind: TargetKind) -> Target:
        if label_name not in by_target:
            by_target[label_name] = Target(name=label_name, kind=kind)
        elif kind != TargetKind.UNKNOWN:
            by_target[label_name].kind = kind
        return by_target[label_name]

    hidden: List[str] = []
    # Store raw actions; interpretation (TUs, flags, deps) is the differ's job.
    for action in container.get("actions", []):
        mnem = action.get("mnemonic", "")
        name = _label_to_name(labels.get(action.get("targetId"), ""))
        args = tuple(action.get("arguments", []))
        outs = tuple(artifacts.get(o, "") for o in action.get("outputIds", []))
        if (mnem in _COMPILE or mnem in _LINK) and _param_file_args(args):
            hidden.append(f"{mnem} {outs[0] if outs else name}: "
                          f"{_param_file_args(args)[0]}")

        if mnem in _COMPILE:
            t = target_for(name, TargetKind.UNKNOWN)
        elif mnem in _LINK:
            primary = outs[0] if outs else ""
            t = target_for(name, _kind_from_link(mnem, primary))
            # Record link INPUTS (archive/solib artifacts from the input depset),
            # not just argv. Bazel feeds many link deps to the linker as depset
            # inputs by PATH rather than as -l/-L argv tokens (e.g. statically
            # linked .a archives, and external solibs), so dep inference from
            # argv alone misses them. Capturing the input libs makes the
            # external-dep closure observable per-target, not only when a dep
            # happens to appear as a -l flag. (Object inputs are filtered by the
            # differ; only archive/shared-lib inputs become deps.)
            link_inputs = depsets.resolve(action.get("inputDepSetIds", []))
            lib_inputs = tuple(
                p for p in (artifacts.get(i, "") for i in link_inputs)
                if p.endswith((".a", ".lo", ".lib", ".so", ".dylib")) or ".so." in p)
            t.actions.append(Action(mnemonic=mnem, arguments=args,
                                    inputs=lib_inputs, outputs=outs))
            continue
        elif mnem in _JAVAC:
            # a java_library produces a jar (an archive of classes) -> STATIC.
            # Record under the neutral 'JavaCompile' mnemonic the differ groups on.
            t = target_for(name, TargetKind.STATIC)
            t.actions.append(Action(mnemonic="JavaCompile", arguments=args,
                                    outputs=outs))
            continue
        elif mnem in _TSPROGRAM:
            # tsc runs as ONE action in Bazel, so we derive per-file
            # TsCompile actions from the input srcs and pool them under a
            # `<tscompile>` target -- same name and structure the npm
            # frontend uses (see extract_npm.py). That's what makes the
            # two models diffable at per-source granularity.
            out_dir = _out_dir_from_args(args)
            per_file = _extract_ts_program(action, out_dir, artifacts, depsets)
            t = target_for("<tscompile>", TargetKind.UNKNOWN)
            t.role = TargetRole.PRODUCTION
            t.actions.extend(per_file)
            continue
        else:
            continue
        t.actions.append(Action(mnemonic=mnem, arguments=args, outputs=outs))

    if hidden:
        raise HiddenArguments(
            f"{len(hidden)} action(s) in {aquery_path} carry their flags in a "
            f"param file, which aquery does not expand (first: {hidden[0]}). "
            "Run aquery again with --features=-compiler_param_file, and with "
            "--features=-linker_param_file unless the toolchain refuses it, "
            "then extract again.")
    for t in by_target.values():
        t.role = _classify_bazel(t)
        model.add(t)
    return model


def _classify_bazel(t: Target) -> TargetRole:
    """Infer role from kind + name + presence of real compile actions. aquery
    has no UTILITY/dashboard concept, so roles here are PRODUCTION/TEST/AGGREGATE.
    A target with no real compile action (only links other libs) is AGGREGATE."""
    # Skip auto-classification for synthetic targets whose role the extractor
    # already set (e.g. <tscompile>). Overwriting them here would demote to
    # AGGREGATE because TsCompile isn't in _COMPILE.
    if t.role != TargetRole.UNKNOWN:
        return t.role
    has_compile = any(
        (a.mnemonic in _COMPILE and _is_real_compile(a.arguments))
        or a.mnemonic == "JavaCompile"
        for a in t.actions)
    if not has_compile and t.kind != TargetKind.INTERFACE:
        return TargetRole.AGGREGATE
    if t.kind == TargetKind.EXECUTABLE and \
            t.name.endswith(("_test", "_tests", "_shim")):
        return TargetRole.TEST
    return TargetRole.PRODUCTION


if __name__ == "__main__":
    if len(sys.argv) != 4:
        sys.exit("usage: extract_bazel.py <aquery.json> <repo_root> <out.json>")
    aq, repo_root, out = sys.argv[1], os.path.abspath(sys.argv[2]), sys.argv[3]
    try:
        model = extract(aq, repo_root)
    except HiddenArguments as e:
        sys.exit(f"extract_bazel.py: {e}")
    dump_model(model, out)
    print(f"wrote {out}")

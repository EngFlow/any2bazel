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

"""End-to-end test: synthetic File-API + aquery JSON -> models -> diff.

The JSON fixtures here mirror the real schemas (codemodel-v2 target objects;
aquery ActionGraphContainer). They let us validate the extractors and the full
pipeline without cmake/bazel installed. Replace with captured real output once
available -- the extractor code does not change.

The fixture describes the SAME tiny project from both sides:
  target 'mylib' (static): compiles src/a.cpp with -DFOO=1 -Iinclude -std=c++17
and asserts the pipeline converges (zero errors), even though the bazel argv
carries the usual injected toolchain defaults.
"""

import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

import extract_bazel
import extract_cmake
from diff import diff_models, summarize
from reconstruct import reconstruct

REPO = "/work/proj"


def _view(model, name):
    """Reconstruct a target into its comparison view (TUs/link_flags/deps).
    Extractors now emit raw actions; the differ reconstructs -- tests assert on
    the reconstructed view, the same shape the diff compares."""
    return reconstruct(model)[name]

# ---- CMake File API codemodel reply (minimal but real-shaped) ----------------
CODEMODEL = {
    "kind": "codemodel",
    "configurations": [{
        "name": "Debug",
        "targets": [{"id": "mylib::@abc", "name": "mylib", "jsonFile": "target-mylib.json"}],
    }],
}
TARGET_MYLIB = {
    "name": "mylib",
    "type": "STATIC_LIBRARY",
    "sources": [{"path": "src/a.cpp"}],
    "compileGroups": [{
        "language": "CXX",
        "sourceIndexes": [0],
        "compileCommandFragments": [{"fragment": "-std=c++17 -Wall"}],
        "defines": [{"define": "FOO=1"}],
        "includes": [{"path": "/work/proj/include"}],
    }],
    "dependencies": [],
}

# ---- Bazel aquery ActionGraphContainer (same project) ------------------------
AQUERY = {
    "artifacts": [
        {"id": 1, "pathFragmentId": 10},   # src/a.cpp
        {"id": 2, "pathFragmentId": 11},   # libmylib.a
    ],
    "pathFragments": [
        {"id": 10, "label": "a.cpp", "parentId": 12},
        {"id": 12, "label": "src"},
        {"id": 11, "label": "libmylib.a", "parentId": 13},
        {"id": 13, "label": "bazel-out"},
    ],
    "targets": [{"id": 100, "label": "//:mylib"}],
    "actions": [
        {
            "mnemonic": "CppCompile",
            "targetId": 100,
            "outputIds": [],
            "arguments": [
                "/usr/bin/clang", "-c", "src/a.cpp",
                "-DFOO=1", "-I", "/work/proj/include", "-std=c++17", "-Wall",
                # injected toolchain defaults that must NOT cause a diff:
                "-iquote", "/work/proj", "-fno-canonical-system-headers",
                "-frandom-seed=xyz", "-g0", "-O2",
            ],
        },
        {
            "mnemonic": "CppArchive",
            "targetId": 100,
            "outputIds": [2],
            "arguments": ["/usr/bin/ar", "rcs", "libmylib.a", "a.o"],
        },
    ],
}


def _write_cmake_fixture(root, codemodel=CODEMODEL, target=TARGET_MYLIB):
    reply = os.path.join(root, "build", ".cmake", "api", "v1", "reply")
    os.makedirs(reply)
    with open(os.path.join(reply, "index-0.json"), "w") as f:
        json.dump({"objects": [{"kind": "codemodel", "jsonFile": "codemodel.json"}]}, f)
    with open(os.path.join(reply, "codemodel.json"), "w") as f:
        json.dump(codemodel, f)
    with open(os.path.join(reply, "target-mylib.json"), "w") as f:
        json.dump(target, f)
    return os.path.join(root, "build")


def test_full_pipeline_converges():
    with tempfile.TemporaryDirectory() as root:
        build = _write_cmake_fixture(root)
        a = extract_cmake.extract(build, REPO)

        aq_path = os.path.join(root, "aquery.json")
        with open(aq_path, "w") as f:
            json.dump(AQUERY, f)
        b = extract_bazel.extract(aq_path, REPO)

        # CMake keeps the target name; Bazel keys by full label (//:mylib ->
        # ':mylib') to avoid cross-package name collisions. Library comparison
        # is by source path, so the differing names still converge.
        assert "mylib" in a.targets, a.targets.keys()
        assert ":mylib" in b.targets, b.targets.keys()
        assert a.targets["mylib"].kind.value == "static_library"
        assert b.targets[":mylib"].kind.value == "static_library"

        res = summarize(diff_models(a, b))
        assert res["converged"], json.dumps(res, indent=2)
        assert res["errors"] == 0, json.dumps(res, indent=2)


def test_cmake_flags_come_after_definitions_so_undefine_applies():
    # CMake emits $DEFINES $INCLUDES $FLAGS: a -UNDEBUG in CMAKE_CXX_FLAGS
    # cancels a NDEBUG compile definition.
    import extract_cmake as ec
    tobj = dict(TARGET_MYLIB, compileGroups=[dict(
        TARGET_MYLIB["compileGroups"][0],
        compileCommandFragments=[{"fragment": "-std=c++17 -UNDEBUG"}],
        defines=[{"define": "NDEBUG"}, {"define": "FOO=1"}])])
    tu = reconstruct(_model_of(ec._parse_target(tobj, REPO)))["mylib"].tus[0]
    assert tu.defines == ("FOO=1",), tu
    assert "-UNDEBUG" in tu.flags, tu  # the last word on NDEBUG: still compared


def _model_of(target):
    from model import BuildSystem, CanonicalModel
    m = CanonicalModel(build_system=BuildSystem.CMAKE, repo_root=REPO)
    m.add(target)
    return m


def test_configured_files_reach_the_diff_end_to_end():
    # The trace -> extract_cmake -> model JSON -> diff path, with the command
    # spelled in capitals as large projects write it.
    from serialize import dump_model, load_model
    with tempfile.TemporaryDirectory() as root:
        build = _write_cmake_fixture(root)
        trace = os.path.join(root, "trace.jsonl")
        with open(trace, "w") as f:
            f.write(json.dumps({"version": {"major": 1, "minor": 2}}) + "\n")
            f.write(json.dumps({"cmd": "CONFIGURE_FILE", "file": REPO + "/CMakeLists.txt",
                                "line": 3, "args": [REPO + "/config.h.in",
                                                    build + "/config.h"]}) + "\n")
        path = os.path.join(root, "model.cmake.json")
        dump_model(extract_cmake.extract(build, REPO, trace), path)
        a = load_model(path)
        assert list(a.configured_files) == ["config.h"], a.configured_files

        aq_path = os.path.join(root, "aquery.json")
        with open(aq_path, "w") as f:
            json.dump(AQUERY, f)
        res = summarize(diff_models(a, extract_bazel.extract(aq_path, REPO)))
        assert res["converged"], res
        kinds = [d["kind"] for d in res["discrepancies"]]
        assert kinds == ["configured_files_not_compared"], kinds


def test_cmake_extracts_canonical_flags():
    with tempfile.TemporaryDirectory() as root:
        build = _write_cmake_fixture(root)
        a = extract_cmake.extract(build, REPO)
        tu = _view(a, "mylib").tus[0]
        assert tu.source == "src/a.cpp"
        assert "FOO=1" in tu.defines
        assert "include" in tu.includes          # made repo-relative
        assert "-std=c++17" in tu.flags


def test_cmake_sources_resolve_against_top_level_source_dir():
    # `cmake -S sub/proj` with repo_root one level up: the File API gives
    # in-tree sources relative to the TOP-LEVEL SOURCE DIR (paths.source), not
    # to repo_root, and out-of-tree sources absolute. TU keys must still be
    # repo-relative, else every source looks missing/extra against Bazel.
    codemodel = dict(CODEMODEL, paths={"source": REPO + "/sub/proj",
                                       "build": REPO + "/sub/proj/build"})
    target = dict(TARGET_MYLIB,
                  sources=[{"path": "src/a.cpp"}, {"path": "/opt/sdk/s.c"}],
                  compileGroups=[dict(TARGET_MYLIB["compileGroups"][0],
                                      sourceIndexes=[0, 1])])
    with tempfile.TemporaryDirectory() as root:
        build = _write_cmake_fixture(root, codemodel, target)
        a = extract_cmake.extract(build, REPO)
        tus = _view(a, "mylib").tu_map()
        assert sorted(tus) == ["/opt/sdk/s.c", "sub/proj/src/a.cpp"], sorted(tus)
        compile_inputs = [act.inputs for act in a.targets["mylib"].actions]
        assert (REPO + "/sub/proj/src/a.cpp",) in compile_inputs, compile_inputs


def test_bazel_infers_kind_and_drops_defaults():
    with tempfile.TemporaryDirectory() as root:
        aq_path = os.path.join(root, "aquery.json")
        with open(aq_path, "w") as f:
            json.dump(AQUERY, f)
        b = extract_bazel.extract(aq_path, REPO)
        tu = _view(b, ":mylib").tus[0]   # full-label key
        # toolchain defaults must be gone after canonicalization
        assert not any("random-seed" in fl for fl in tu.flags)
        assert "-fno-canonical-system-headers" not in tu.flags
        assert "include" in tu.includes


def test_header_processing_actions_are_not_tus():
    # Bazel's parse_headers/layering_check feature compiles headers standalone
    # (-xc++-header) to check self-containment. These are NOT translation units
    # and must not appear in the model (else every header is a spurious extra_tu).
    aquery = {
        "artifacts": [{"id": 1, "pathFragmentId": 10}],
        "pathFragments": [{"id": 10, "label": "re2.h", "parentId": 11},
                          {"id": 11, "label": "re2"}],
        "targets": [{"id": 100, "label": "//:re2"}],
        "actions": [
            {"mnemonic": "CppCompile", "targetId": 100, "outputIds": [],
             "arguments": ["clang", "-xc++-header", "-c", "re2/re2.h",
                           "-o", "re2/re2.h.processed", "-DFOO=1"]},
            {"mnemonic": "CppCompile", "targetId": 100, "outputIds": [],
             "arguments": ["clang", "-c", "re2/re2.cc", "-o", "re2.o", "-DFOO=1"]},
        ],
    }
    with tempfile.TemporaryDirectory() as root:
        aq_path = os.path.join(root, "aquery.json")
        with open(aq_path, "w") as f:
            json.dump(aquery, f)
        b = extract_bazel.extract(aq_path, REPO)
        views = reconstruct(b)
        srcs = [tu.source for v in views.values() for tu in v.tus]
        assert "re2/re2.cc" in srcs, srcs           # real TU kept
        assert not any(s.endswith(".h") for s in srcs), srcs  # header dropped


def test_bazel_objccompile_is_a_real_compile():
    # objc_library sources (.m/.mm) show up under Bazel's ObjcCompile mnemonic,
    # not CppCompile. CMake's File API has no such split -- it reports them as
    # CppCompile too -- so ObjcCompile must land in the same TU bucket, or an
    # Objective-C target's sources silently vanish from the Bazel model (they
    # still compile fine; only the extractor's view of them was missing).
    aquery = {
        "artifacts": [{"id": 1, "pathFragmentId": 10}],
        "pathFragments": [{"id": 10, "label": "cocoa_init.o", "parentId": 11},
                          {"id": 11, "label": "bazel-out"}],
        "targets": [{"id": 100, "label": "//:glfw_cocoa"}],
        "actions": [
            {"mnemonic": "ObjcCompile", "targetId": 100, "outputIds": [1],
             "arguments": ["clang", "-c", "src/cocoa_init.m",
                           "-o", "bazel-out/cocoa_init.o", "-DFOO=1"]},
        ],
    }
    with tempfile.TemporaryDirectory() as root:
        aq_path = os.path.join(root, "aquery.json")
        with open(aq_path, "w") as f:
            json.dump(aquery, f)
        b = extract_bazel.extract(aq_path, REPO)
        t = _view(b, ":glfw_cocoa")
        srcs = [tu.source for tu in t.tus]
        assert "src/cocoa_init.m" in srcs, srcs
        assert t.role.value == "production", t.role


def test_bazel_extracts_link_flags_from_cpplink():
    # A CppLink action: link flags must be extracted; driver mechanics (wrapper,
    # -o/output), object/archive inputs and -l libs must be dropped.
    aquery = {
        "artifacts": [{"id": 1, "pathFragmentId": 10}],
        "pathFragments": [{"id": 10, "label": "app", "parentId": 11},
                          {"id": 11, "label": "bazel-out"}],
        "targets": [{"id": 100, "label": "//:app"}],
        "actions": [
            {"mnemonic": "CppCompile", "targetId": 100, "outputIds": [],
             "arguments": ["clang", "-c", "main.cc", "-o", "main.o", "-DFOO=1"]},
            {"mnemonic": "CppLink", "targetId": 100, "outputIds": [1],
             "arguments": ["cc_wrapper.sh", "-o", "bazel-out/app",
                           "bazel-out/_objs/app/main.o", "bazel-out/libfoo.a",
                           "-pthread", "-Wl,--gc-sections", "-lm",
                           "-headerpad_max_install_names"]},
        ],
    }
    with tempfile.TemporaryDirectory() as root:
        aq_path = os.path.join(root, "aquery.json")
        with open(aq_path, "w") as f:
            json.dump(aquery, f)
        b = extract_bazel.extract(aq_path, REPO)
        t = _view(b, ":app")
        assert t.kind.value == "executable"
        assert "-pthread" in t.link_flags
        assert "-Wl,--gc-sections" in t.link_flags
        # inputs / -l / driver / toolchain noise must NOT be link flags
        for junk in ("-o", "-lm", "-headerpad_max_install_names"):
            assert junk not in t.link_flags, (junk, t.link_flags)
        assert not any(f.endswith((".o", ".a")) for f in t.link_flags)
        # the in-project archive becomes an INTERNAL dep (not external, not a flag)
        foo = next((d for d in t.deps if d.name == "foo"), None)
        assert foo is not None and not foo.external, t.deps


def test_cmake_link_interface_flags_become_link_flags():
    # Flags a dependency carries on its LINK INTERFACE arrive in the File API's
    # "libraries" fragments, not "flags". They must reach the link-flag
    # comparison; library positioning/rpath flags must not.
    import extract_cmake as ec
    from model import Target, TargetKind
    tobj = {"link": {"commandFragments": [
        {"fragment": "-rdynamic", "role": "flags"},
        {"fragment": "-Xlinker -export-dynamic", "role": "libraries"},
        {"fragment": "-fopenmp", "role": "libraries"},
        {"fragment": "-Wl,-rpath,/work/proj/build/lib", "role": "libraries"},
        {"fragment": "-Wl,--rpath,/work/proj/build/lib", "role": "libraries"},
        {"fragment": "-Xlinker -rpath -Xlinker /work/proj/build/lib",
         "role": "libraries"},
        {"fragment": "-lz", "role": "libraries"},
        {"fragment": "/usr/lib/libpython3.12.so", "role": "libraries"},
        {"fragment": "-Wl,--whole-archive", "role": "libraries"},
        {"fragment": "lib/libplugins.a", "role": "libraries"},
        {"fragment": "-Wl,--no-whole-archive", "role": "libraries"},
        {"fragment": "-L/opt/lib", "role": "libraryPath"},
        # search paths and frameworks under the "libraries" role are not flags
        {"fragment": "-L/opt/other/lib", "role": "libraries"},
        {"fragment": "-framework Cocoa", "role": "libraries"},
    ]}}
    t = Target("blender", TargetKind.EXECUTABLE)
    ec._attach_deps(t, tobj, {})
    from model import BuildSystem
    from reconstruct import reconstruct_target
    v = reconstruct_target(t, BuildSystem.CMAKE, REPO)
    assert v.link_flags == ("-Wl,-export-dynamic", "-fopenmp", "-rdynamic"), v.link_flags
    assert sorted(d.name for d in v.deps) == ["Cocoa", "plugins", "python3.12", "z"], \
        v.deps


def test_library_file_is_named_as_dash_l_names_it():
    # A library FILE and `-l<name>` must give one dep name, on both sides, or a
    # library linked by path on one side and by -l on the other is a false
    # missing_dep; and a name that carries a version (python3.12, glib-2.0)
    # must not be cut at its first dot, or 3.11 and 3.12 compare equal.
    import extract_cmake as ec
    from canonicalize import library_name
    from reconstruct import _archive_identity, _lib_identity
    cases = [
        ("libpython3.12.so", "python3.12"),
        ("libpython3.12.so.1.0", "python3.12"),
        ("libpython3.11.so", "python3.11"),
        ("libpython3.12.a", "python3.12"),
        ("libglib-2.0.so", "glib-2.0"),
        ("libglib-2.0.so.0.8000.0", "glib-2.0"),
        ("libsigc-3.0.a", "sigc-3.0"),
        ("libfmt.so.12.2.0", "fmt"),
        ("libcatch2_main.a", "catch2_main"),
        ("libz.so", "z"),
        ("libfoo.dll.a", "foo"),
        ("foo.lib", "foo"),
        # macOS: the version sits before the extension, so the first dot rules
        ("libfmt.12.dylib", "fmt"),
        ("libz.dylib", "z"),
    ]
    for name, want in cases:
        assert library_name("/usr/lib/" + name) == want, (name, library_name(name))
        assert _lib_identity("external/dep+/" + name) == want, name
        if name.startswith("lib"):
            assert ec._library_identity("/usr/lib/" + name) == want, name
    for name, want in cases:
        if name.endswith((".a", ".lib")):
            assert _archive_identity("bazel-out/k8-opt/bin/" + name) == want, name
    # the same name -l gives
    assert ec._library_identity("-lpython3.12") == "python3.12"
    assert ec._library_identity("-lglib-2.0") == "glib-2.0"
    # not libraries
    assert library_name("main.o") is None and library_name("-lz") is None
    assert _lib_identity("bazel-out/k8-opt/bin/_objs/app/main.o") is None


def test_bazel_solib_rpaths_are_toolchain_noise():
    # A realistic Bazel CppLink argv: its -Xlinker rpath pairs fold to -Wl,
    # tokens, which must not surface as Bazel-only link flags.
    from canonicalize import canonicalize_link_flags
    argv = ["external/toolchain/cc_wrapper.sh", "-o", "bazel-out/k8-opt/bin/app",
            "-Xlinker", "-rpath", "-Xlinker", "$ORIGIN/_solib_k8/_U_S_Sfoo",
            "-Xlinker", "-rpath", "-Xlinker", "$EXEC_ORIGIN/_solib_k8/_U_S_Sfoo",
            "-Xlinker", "-rpath", "-Xlinker",
            "@loader_path/../_solib_darwin_arm64/_U_S_Sfoo",
            "-Lbazel-out/k8-opt/bin/_solib_k8/_U_S_Sfoo", "-lfoo",
            "bazel-out/k8-opt/bin/_objs/app/main.o", "-Wl,-S", "-pthread",
            "-Xlinker", "-export-dynamic"]
    assert canonicalize_link_flags(argv, is_bazel=True) == \
        ("-Wl,-export-dynamic", "-pthread")


def test_project_rpaths_in_linkopts_are_kept_and_compared():
    # A project's own rpath flags copied into linkopts must survive on the
    # Bazel side (only the toolchain's _solib_ rpaths are noise), in any
    # spelling, or they become false cmake-only errors.
    from canonicalize import canonicalize_link_flags
    from config import MigrationConfig
    from diff import _diff_link_flags
    from reconstruct import TargetView
    from model import TargetKind, TargetRole
    preamble = ["cc_wrapper.sh", "-o", "bazel-out/k8-opt/bin/app",
                "-Xlinker", "-rpath", "-Xlinker", "$ORIGIN/_solib_k8/_U_S_Sfoo"]

    def converges(cmake_flags, bazel_flags):
        cmake = canonicalize_link_flags(cmake_flags, is_bazel=False)
        bazel = canonicalize_link_flags(preamble + bazel_flags, is_bazel=True)
        views = [TargetView("app", TargetKind.EXECUTABLE, TargetRole.PRODUCTION,
                            link_flags=lf) for lf in (cmake, bazel)]
        return _diff_link_flags("app", views[0], views[1], MigrationConfig()) == []

    project = ["-Wl,-rpath,$ORIGIN/../lib", "-Wl,-rpath=/opt/lib",
               "-Wl,-rpath-link,/opt/lib"]
    assert canonicalize_link_flags(preamble + project, is_bazel=True) == \
        tuple(sorted(project))
    assert converges(project, project)
    # two linker arguments (CMake's LINKER:-rpath,DIR under Clang is exactly
    # -Xlinker -rpath -Xlinker DIR), and the -Wl, pair spelling
    for two in (["-Xlinker", "-rpath", "-Xlinker", "/opt/lib"],
                ["-Wl,-rpath", "-Wl,/opt/lib"],
                ["-Xlinker", "-rpath", "-Xlinker", "@executable_path/../Frameworks"]):
        assert converges(two, two), two
    # across spellings: one rpath, however it is written
    assert converges(["-Xlinker", "-rpath", "-Xlinker", "/x"], ["-Wl,-rpath,/x"])
    assert converges(["-Wl,-rpath,/x"], ["-Wl,-rpath", "-Wl,/x"])
    # and a genuinely missing project rpath is still caught
    assert not converges(["-Xlinker", "-rpath", "-Xlinker", "/opt/lib"], [])
    # only Bazel's own $ORIGIN/.../_solib_<cpu>/ rpaths are noise, not a
    # project path that merely contains _solib_
    assert converges(["-Wl,-rpath,/opt/_solib_/lib"], ["-Wl,-rpath,/opt/_solib_/lib"])
    assert not converges(["-Wl,-rpath,/opt/_solib_/lib"], [])


def test_xlinker_pairs_fold_to_wl_on_both_sides():
    from canonicalize import canonicalize_link_flags
    assert canonicalize_link_flags(["-Xlinker", "-export-dynamic"], is_bazel=False) \
        == ("-Wl,-export-dynamic",)
    assert canonicalize_link_flags(["cc_wrapper.sh", "-o", "out", "-Xlinker",
                                    "-export-dynamic"], is_bazel=True) \
        == ("-Wl,-export-dynamic",)


def test_bazel_refuses_arguments_hidden_in_a_param_file():
    # Under compiler_param_file, aquery reports a compile as the compiler and
    # one `@….params` entry; the file exists only after a build. A model made
    # from that has no flags, and would compare as if the TU had none.
    def aquery(compile_args, link_args):
        return {
            "artifacts": [{"id": 1, "pathFragmentId": 10}],
            "pathFragments": [{"id": 10, "label": "app", "parentId": 11},
                              {"id": 11, "label": "bazel-out"}],
            "targets": [{"id": 100, "label": "//:app"}],
            "actions": [
                {"mnemonic": "CppCompile", "targetId": 100, "outputIds": [],
                 "arguments": compile_args},
                {"mnemonic": "CppLink", "targetId": 100, "outputIds": [1],
                 "arguments": link_args},
            ],
        }

    full_compile = ["gcc", "-c", "main.cc", "-o", "main.o", "-DFOO=1"]
    full_link = ["gcc", "-o", "bazel-out/app", "bazel-out/_objs/app/main.o",
                 "-Wl,-rpath,@loader_path/../lib", "-pthread"]
    cases = [
        (full_compile, full_link, None),
        (["gcc", "@bazel-out/k8-fastbuild/bin/_objs/app/main.pic.o.params"],
         full_link, "CppCompile"),
        (full_compile, ["gcc", "@bazel-out/k8-fastbuild/bin/app-2.params"],
         "CppLink bazel-out/app"),
    ]
    for compile_args, link_args, want in cases:
        with tempfile.TemporaryDirectory() as root:
            aq_path = os.path.join(root, "aquery.json")
            with open(aq_path, "w") as f:
                json.dump(aquery(compile_args, link_args), f)
            try:
                extract_bazel.extract(aq_path, REPO)
                raised = None
            except extract_bazel.HiddenArguments as e:
                raised = str(e)
            if want is None:
                assert raised is None, raised
            else:
                assert raised and want in raised and ".params" in raised, raised
                assert "--features=-compiler_param_file" in raised


def test_bazel_external_archive_is_external_dep():
    # An archive linked by PATH from external/ (a bzlmod module, e.g. catch2)
    # must be captured as an EXTERNAL dep -- previously dropped (only -l deps
    # were captured), which is the spdlog Catch2Main gap.
    aquery = {
        "artifacts": [{"id": 1, "pathFragmentId": 10}],
        "pathFragments": [{"id": 10, "label": "app", "parentId": 11},
                          {"id": 11, "label": "bazel-out"}],
        "targets": [{"id": 100, "label": "//:app"}],
        "actions": [
            {"mnemonic": "CppCompile", "targetId": 100, "outputIds": [],
             "arguments": ["clang", "-c", "main.cc", "-o", "main.o"]},
            {"mnemonic": "CppLink", "targetId": 100, "outputIds": [1],
             "arguments": ["cc_wrapper.sh", "-o", "bazel-out/app",
                           "bazel-out/_objs/app/main.o",
                           "bazel-out/bin/libmylib.a",                     # internal
                           "bazel-out/bin/external/catch2+/libcatch2_main.a"]},  # external
        ],
    }
    with tempfile.TemporaryDirectory() as root:
        aq_path = os.path.join(root, "aquery.json")
        with open(aq_path, "w") as f:
            json.dump(aquery, f)
        b = extract_bazel.extract(aq_path, REPO)
        deps = {d.name: d.external for d in _view(b, ":app").deps}
        assert deps.get("catch2_main") is True, deps   # external archive captured
        assert deps.get("mylib") is False, deps         # internal archive captured


def test_bazel_recovers_javac_as_javacompile():
    # Bazel's Java compile mnemonic is 'Javac'; the extractor maps it to the
    # neutral 'JavaCompile' so it reconstructs into a CompileGroup, same as
    # Maven. Turbine (header/ijar) and JavaSourceJar (packaging) are skipped.
    aquery = {
        "artifacts": [{"id": 1, "pathFragmentId": 10}],
        "pathFragments": [{"id": 10, "label": "libguava.jar", "parentId": 11},
                          {"id": 11, "label": "bazel-out"}],
        "targets": [{"id": 100, "label": "//guava:guava"}],
        "actions": [
            {"mnemonic": "Javac", "targetId": 100, "outputIds": [1],
             "arguments": ["java", "-jar", "JavaBuilder.jar",
                           "guava/src/com/x/A.java", "guava/src/com/x/B.java"]},
            {"mnemonic": "Turbine", "targetId": 100, "outputIds": [],
             "arguments": ["turbine", "guava/src/com/x/A.java"]},
            {"mnemonic": "JavaSourceJar", "targetId": 100, "outputIds": [],
             "arguments": ["zip", "src.jar"]},
        ],
    }
    with tempfile.TemporaryDirectory() as root:
        aq_path = os.path.join(root, "aquery.json")
        with open(aq_path, "w") as f:
            json.dump(aquery, f)
        b = extract_bazel.extract(aq_path, "/repo")
        t = b.targets["guava:guava"]
        # exactly one action, the Javac mapped to JavaCompile (Turbine/SourceJar
        # dropped)
        mnems = [a.mnemonic for a in t.actions]
        assert mnems == ["JavaCompile"], mnems
        v = _view(b, "guava:guava")
        assert len(v.compile_groups) == 1
        assert v.compile_groups[0].sources == ("guava/src/com/x/A.java",
                                               "guava/src/com/x/B.java")


# ---- depSet resolution (aquery input closures) ------------------------------
# Regression tests for the DAG walk behind TsProgram's input closure. This path
# had NO coverage, and the original implementation was unusable on any large
# graph: on cloudflare/workerd it was OOM-killed at 2.7GB having enumerated 349M
# artifact IDs, because it counted PATHS through a shared DAG rather than nodes.

def _depset_container(dsets):
    return {"depSetOfFiles": [dict(d) for d in dsets]}


def test_depsets_resolve_transitively():
    r = extract_bazel.DepsetResolver(_depset_container([
        {"id": 1, "directArtifactIds": [10], "transitiveDepSetIds": [2, 3]},
        {"id": 2, "directArtifactIds": [20]},
        {"id": 3, "directArtifactIds": [30], "transitiveDepSetIds": [4]},
        {"id": 4, "directArtifactIds": [40]},
    ]))
    assert sorted(r.resolve([1])) == [10, 20, 30, 40]
    # a leaf depSet resolves to just its own artifacts
    assert sorted(r.resolve([3])) == [30, 40]
    # unions of several depSets, and unknown ids, are handled
    assert sorted(r.resolve([2, 4])) == [20, 40]
    assert r.resolve([999]) == []
    assert r.resolve([]) == []


def test_depsets_dedupe_diamond():
    """A depSet reachable by two paths must be counted ONCE.

    The original implementation concatenated child LISTS, so a shared node was
    repeated once per path through the DAG -- counting paths, not nodes.
    """
    r = extract_bazel.DepsetResolver(_depset_container([
        {"id": 1, "transitiveDepSetIds": [2, 3]},
        {"id": 2, "directArtifactIds": [99], "transitiveDepSetIds": [4]},
        {"id": 3, "directArtifactIds": [99], "transitiveDepSetIds": [4]},
        {"id": 4, "directArtifactIds": [99, 100]},
    ]))
    assert sorted(r.resolve([1])) == [99, 100]


def test_depsets_do_not_blow_up_on_shared_dag():
    """The workerd blocker, in miniature.

    A chain where every level references the two levels below it has a number of
    ROOT->LEAF PATHS that grows like Fibonacci, while the node count grows
    linearly. Path-counting flattening is therefore exponential in the depth: at
    depth 60 it would enumerate ~1e12 entries. A visited-set walk is linear, so
    this returns immediately.
    """
    depth = 60
    dsets = [{"id": 1, "directArtifactIds": [1]},
             {"id": 2, "directArtifactIds": [2]}]
    for i in range(3, depth + 1):
        dsets.append({"id": i, "directArtifactIds": [i],
                      "transitiveDepSetIds": [i - 1, i - 2]})
    r = extract_bazel.DepsetResolver(_depset_container(dsets))
    assert sorted(r.resolve([depth])) == list(range(1, depth + 1))


def test_depsets_survive_a_cycle():
    """Defensive: a self- or mutually-referencing depSet must not hang.

    Real aquery output is acyclic, but the original recursion would have
    recursed forever (RecursionError) on malformed input rather than degrading.
    """
    r = extract_bazel.DepsetResolver(_depset_container([
        {"id": 1, "directArtifactIds": [10], "transitiveDepSetIds": [2]},
        {"id": 2, "directArtifactIds": [20], "transitiveDepSetIds": [1, 2]},
    ]))
    assert sorted(r.resolve([1])) == [10, 20]


class _WatchedDepset(dict):
    """A depSet that records whether anything read its contents."""

    def get(self, key, default=None):
        if key in ("directArtifactIds", "transitiveDepSetIds"):
            self["_read"] = True
        return dict.get(self, key, default)


def test_depsets_are_not_indexed_eagerly():
    """Resolution is on demand: only the depSets actually reached are walked.

    Only the TS path consumes input closures, so a build with no such action
    (i.e. every C++ project, and workerd) must pay nothing for the rest of the
    graph. The original implementation indexed ALL depSets up front and threw
    the result away.

    Checked behaviourally: an unreachable component must never be read. Doing
    this with a watcher rather than by timing/memory keeps the failure a clean
    assertion instead of an OOM.
    """
    reached = _WatchedDepset({"id": 1, "directArtifactIds": [10]})
    unreached = _WatchedDepset({"id": 2, "directArtifactIds": [20],
                                "transitiveDepSetIds": [3]})
    r = extract_bazel.DepsetResolver({"depSetOfFiles": [reached, unreached]})
    assert not reached.get("_read") and not unreached.get("_read"), \
        "resolver walked the DAG at construction time"
    assert r.resolve([1]) == [10]
    assert reached.get("_read"), "reached depSet was not read"
    assert not unreached.get("_read"), \
        "resolver walked a depSet outside the requested closure"


def test_ts_program_splits_into_per_file_tscompile_actions():
    """TsProgram -> one TsCompile per real .ts source, via the input closure.

    Also covers the filtering: .d.ts (type-only), non-src/ inputs (node_modules,
    tsconfig) produce no TsCompile action.
    """
    aquery = {
        "artifacts": [
            {"id": 1, "pathFragmentId": 1},   # src/a.ts        -> emitted
            {"id": 2, "pathFragmentId": 2},   # src/b.d.ts      -> type-only
            {"id": 3, "pathFragmentId": 3},   # node_modules/x.ts -> not src/
            {"id": 4, "pathFragmentId": 4},   # src/sub/c.ts    -> emitted
        ],
        "pathFragments": [
            {"id": 10, "label": "src"},
            {"id": 1, "label": "a.ts", "parentId": 10},
            {"id": 2, "label": "b.d.ts", "parentId": 10},
            {"id": 11, "label": "node_modules"},
            {"id": 3, "label": "x.ts", "parentId": 11},
            {"id": 12, "label": "sub", "parentId": 10},
            {"id": 4, "label": "c.ts", "parentId": 12},
        ],
        "targets": [{"id": 1, "label": "//:ts"}],
        # the sources arrive through a TRANSITIVE depSet, not a flat one
        "depSetOfFiles": [
            {"id": 1, "directArtifactIds": [1, 2], "transitiveDepSetIds": [2]},
            {"id": 2, "directArtifactIds": [3, 4]},
        ],
        "actions": [{
            "mnemonic": "TsProgram", "targetId": 1, "inputDepSetIds": [1],
            "arguments": ["tsc", "--outDir",
                          "bazel-out/k8-fastbuild/bin/out-build"],
        }],
    }
    with tempfile.TemporaryDirectory() as root:
        aq_path = os.path.join(root, "aquery.json")
        with open(aq_path, "w") as f:
            json.dump(aquery, f)
        b = extract_bazel.extract(aq_path, "/repo")
        t = b.targets["<tscompile>"]
        assert all(a.mnemonic == "TsCompile" for a in t.actions)
        assert sorted(a.inputs[0] for a in t.actions) == ["src/a.ts",
                                                          "src/sub/c.ts"]
        outs = {a.inputs[0]: a.outputs for a in t.actions}
        assert outs["src/a.ts"] == ("out-build/a.js", "out-build/a.js.map")
        assert outs["src/sub/c.ts"] == ("out-build/sub/c.js",
                                        "out-build/sub/c.js.map")
        # role is set by the extractor and must not be demoted to AGGREGATE
        assert t.role.value == "production", t.role


if __name__ == "__main__":
    import traceback
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    for fn in fns:
        try:
            fn(); print(f"PASS {fn.__name__}")
        except Exception:
            failed += 1; print(f"FAIL {fn.__name__}"); traceback.print_exc()
    print(f"\n{len(fns) - failed}/{len(fns)} passed")
    sys.exit(1 if failed else 0)

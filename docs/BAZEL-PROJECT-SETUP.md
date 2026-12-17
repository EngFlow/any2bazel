# Set up a Bazel project

This document outlines proper procedures for setting up a new Bazel project. It
does NOT cover broader guidance for authoring `BUILD.bazel` files during a migration.

## Files to create

| file | purpose |
|---|---|
| `.bazelversion` | The Bazel version in use by the project. Can affect module version resolution. |
| `.bazelrc` | Bazel flags applied to every build, and configuration groupings |
| `MODULE.bazel` | External dependencies, package managers, and some configuration |
| `BUILD.bazel` | Build files that define targets to build |
| `REPO.bazel` | Ignore nested Bazel projects |

### `.bazelversion`

Always prefer to start with the latest Bazel:

```console
curl -s https://api.github.com/repos/bazelbuild/bazel/releases/latest | python3 -c 'import json, sys; print(json.load(sys.stdin)["name"])' > .bazelversion
```

### `.bazelrc`

If a `.bazelrc` file does not exist, start using this template:

```
# Ensure that the dependency versions in the MODULE.bazel file match the resolved
# versions.
common --check_direct_dependencies=error
```

Add to it:

- **Global compile/link flags**: Any flag that should apply to every TU should
  be set up as global `common --copt`/`common --cxxopt` lines rather than in the
  `copts` of every individual target. These will be learned during the migration.
- **Settings that mirror the reference build** (its optimization level, say) as
  plain `build` lines, not a named `--config`, so that a plain
  `bazel build //...` is the correctly migrated build.

### `MODULE.bazel`

Most projects will use at least the `rules_[language]` module associated
with the coding languages in the project, and often quickly require dependencies
like `bazel_skylib`, `platforms`, and `googletest`.

When adding a dependency, generally prefer the latest available release. To
identify the latest version of a dependency, do not rely on your memory, always
fetch it using this command (or similar):

```console
for m in rules_cc platforms googletest; do printf "%s: " $m; curl -s https://bcr.bazel.build/modules/$m/metadata.json | python3 -c 'import json, sys; print(" ".join(json.load(sys.stdin)["versions"][-3:]))'; done
```

When migrating projects that will go in the BCR and strive to be maximally
compatible as a dependency (e.g. `sqlite`, `nlohmann_json`), pick the lowest
reasonably necessary version of module dependencies required for correct
operation.

By default, the version of a Bazel module dependency in a `MODULE.bazel` file is
not always the one that Bazel selects. The recommended
`--check_direct_dependencies=error` flag actually enforces that the versions in
the `MODULE.bazel` file are the ones that Bazel actually selects.

#### The Bazel version affects resolved module dependency versions

The selected Bazel version can affect resolve dependency versions. Bazel's
MVS treats the version of a `bazel_dep` as a *floor*, and the binding floor is
sometimes `bazel_tools` which is built into Bazel itself. For example, the same
one-line `MODULE.bazel` declaring `rules_cc 0.0.16`, resolves to different
resolved versions under three different Bazel versions:

| Bazel | resolved `rules_cc` |
|---|---|
| 7.5.0 | 0.0.16 |
| 8.4.2 | **0.1.1** |
| 9.2.0 | **0.2.17** |

This usually affects *upgrades* the most: updating Bazel can pull rulesets to
higher versions with no change to `MODULE.bazel`.

### Exclude nested Bazel projects with `REPO.bazel` (Optional)

A vendored submodule or a package in `node_modules` may carry its own
`BUILD.bazel` or `WORKSPACE`, which then fails `bazel build //...`.
Exclude them from the main build tree by placing them in a `REPO.bazel` file:

```
ignore_directories(
  "node_modules",
  "third_party/abseil",
)
```

### `BUILD.bazel` files

If no `BUILD.bazel` files exist for the project under migration, it's good to
create them early to delineate package boundaries. Typically, one `BUILD.bazel`
file should live alongside a corresponding build file from the original build
system. Some Examples of such files:

* `BUILD.gn`
* `CMakeLists.txt`
* `Makefile.am`
* `Android.bp`
* `build.gradle` and `build.gradle.kts`
* `makefile` and `Makefile`

Small single language projects with built-in package managers (JavaScript, Go,
Rust, Python, Dart) tend to have built-in build systems that are simpler and
only require a single `BUILD.bazel` file at the root of the project.

## Set up `.gitignore`

Ensure the project's gitignore excludes generated bazel build directories,
and working directories for this skill:
```
/.any2bazel/
/bazel-*
```

## BUILD file pitfalls

- **`includes = ["."]` in a root package is rejected** ("resolves to workspace
  root"). Pass `--cxxopt=-I.` in `.bazelrc` instead, and use `includes` only
  for subdirectories.
- **Prefer explicit source lists to globs.** Ladybird's `glob(["AK/*.cpp"])`
  pulled in `DemangleWindows.cpp`, which the reference compiles only on
  Windows. Take each target's sources from the reference model.

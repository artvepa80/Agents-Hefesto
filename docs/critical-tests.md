# Critical-test regression guard (`critical_tests`)

A test suite can stay green while a change deletes, skips or empties the tests
that protect a requirement. The `critical_tests` section names those tests so
Hefesto can compare them between the base and head of a pull request.
`hefesto pr-review` runs the comparison on every pull request and fails the
run when a `block` entry is affected (see [In `hefesto pr-review`](#in-hefesto-pr-review)).
A config without `critical_tests` behaves exactly as before.

## Configuration

Add the section to the repository's root `.hefesto.yaml` (or `.hefesto.yml`):

```yaml
critical_tests:
  enforcement: warn            # optional: warn (default) or block
  entries:
    - id: authorization        # unique within the section
      requirement: "Users must not access resources they do not own."
      tests:
        - tests/test_authorization.py::test_denies_unauthorized_access
        - tests/test_authorization.py::TestAdmin::test_admin_only
      enforcement: block       # optional: overrides the section value
```

| Key | Required | Meaning |
|-----|----------|---------|
| `enforcement` | no | Default for every entry: `warn` (default) or `block`. |
| `entries` | yes | At least one entry. |
| `entries[].id` | yes | Unique, non-empty string. |
| `entries[].requirement` | yes | What the tests protect, in plain words. |
| `entries[].tests` | yes | At least one pytest node ID: `path.py::test` or `path.py::Class::test`. |
| `entries[].enforcement` | no | `warn` or `block`; defaults to the section value. |

Rules:

- Node IDs are repository-relative with `/` separators (`./` is dropped).
  Absolute paths, `..`, `\` and `[param]` suffixes are rejected: list the test
  function, and every parametrized case is covered by it.
- Unknown keys anywhere in the section are an error, as are duplicate ids and
  the same node ID listed twice in one entry. The same test may appear in
  several entries.
- `hefesto analyze` validates the section (an invalid one exits 2, like any
  config error) and otherwise ignores it. `exclude` does not apply to the
  tests listed here.

## What the comparator reports

`hefesto.critical_tests.comparator.compare_tests(base_source, head_source,
qualnames)` compares one test file's base and head sources (`head_source` is
`None` when the file was deleted). It does not run git or the tests. For each
mapped test that exists in the base:

| Kind | When | Warn-only |
|------|------|-----------|
| `DELETED` | No definition in the head: the function or file was removed, or the test was renamed. | no |
| `SKIPPED` | A new `skip`/`skipif`/`xfail` marker, `unittest.skip*`, `pytest.skip()`/`pytest.xfail()`/`self.skipTest()` call, `pytestmark`, or `__test__ = False`, at function, class or module level. | only when every new marker is a `skipif` on the platform alone (`sys.platform`, `os.name`, `platform.system()`, `platform.machine()`) |
| `TRIVIALIZED` | The base had assertions and the head has none that can run. | no |
| `ASSERTS_REDUCED` | Fewer assertions than the base, but at least one. | always: a lower count is a reason to review, not a proven regression |

Each change carries a `rule_id` (`CT_DELETED`, `CT_SKIPPED`, `CT_TRIVIALIZED`,
`CT_ASSERTS_REDUCED`).

Counted as assertions: `assert` statements (not `assert <constant>`),
`pytest.raises`/`pytest.warns`/`pytest.deprecated_call` (as a call or in
`with`), and calls whose name starts with `assert` (`self.assertEqual`,
`mock.assert_called_once_with`), `check_` or `verify_`. Not counted: anything
after a top-level `return`, the body of `if False:` (or another falsy
constant), and nested functions or classes.

When a name is defined more than once in a module or class, the last
definition is used, as in Python. Formatting-only changes produce no report.

## In `hefesto pr-review`

When `.hefesto.yaml` (or `.hefesto.yml`) at the base commit has a
`critical_tests` section, `hefesto pr-review` compares every mapped test the
pull request touches and adds a `critical_tests` key to its JSON. When no
config at the base, the merge-base or the head has the section, the output is
the same as before, byte for byte.

**Which policy decides.** The one at the base commit (`--base`; on GitHub
Actions `origin/<base branch>`), read with git. The head's copy never decides,
so a pull request cannot relax the policy for itself, and a branch that
started before the policy, or one of its entries, existed is still checked
against it. Tests are compared from the merge-base to the head. A test file
that the base branch renamed after the merge-base is compared at its old path.

**What fails the run** (exit 1, after the JSON is printed), only when the base
has a valid policy:

- a test of a `block` entry is `DELETED`, `SKIPPED` or `TRIVIALIZED`. Warn-only
  changes (`ASSERTS_REDUCED`, a `skipif` on the platform alone) never fail;
- the head weakens the policy for a `block` entry (`CT_POLICY_WEAKENED`) or
  makes the config unreadable (`CT_POLICY_INVALID`);
- the head side of a file with a `block` test cannot be parsed, so its tests
  cannot be compared.

`warn` entries never fail the run. `--critical-tests-advisory` reports the
same results and keeps the exit code. A summary goes to stderr: one line per
finding, policy change and error, then `Critical tests: blocking (exit 1)`.
With `--post`, the inline comments are posted as before; critical-test results
are not posted as comments.

**Policy integrity.** What the head changes in the policy, compared with the
policy at the merge-base:

| Rule | Kind | When | Fails the run |
|------|------|------|---------------|
| `CT_POLICY_WEAKENED` | `ENTRY_REMOVED` | An entry is not in the head policy. Renaming an `id` counts as removing it. | for a `block` entry |
| `CT_POLICY_WEAKENED` | `TEST_REMOVED` | A test is no longer listed in its entry. | for a `block` entry |
| `CT_POLICY_WEAKENED` | `ENFORCEMENT_LOWERED` | An entry goes from `block` to `warn`, directly or through the section default. | yes |
| `CT_POLICY_WEAKENED` | `SECTION_REMOVED` | The head has no `critical_tests` section, or no config file. | for a `block` entry |
| `CT_POLICY_MIGRATED` | `TEST_MOVED` | The test's file was renamed (a git rename) and the head lists the test at the new path. | no |
| `CT_POLICY_INVALID` | `UNREADABLE` | The head config cannot be read: invalid YAML or section, not UTF-8, or both `.hefesto.yaml` and `.hefesto.yml`. | when any entry is `block` |

Changes are reported only when the pull request touches the config, and only
where the head is weaker than the base policy: an entry the base branch already
removed or lowered is not reported against an older branch. Adding entries or
tests, raising `warn` to `block` and rewording a `requirement` are not
reported. After renaming a test file, update `.hefesto.yaml` in the same pull
request; that is `CT_POLICY_MIGRATED`.

**JSON.**

```json
"critical_tests": {
  "version": 1,
  "enforced": true,
  "policy_ref": "<base commit>",
  "policy_path": ".hefesto.yaml",
  "merge_base": "<merge-base commit>",
  "blocking": true,
  "advisory": false,
  "findings": [
    {
      "nodeid": "tests/test_authorization.py::test_denies_unauthorized_access",
      "rule_id": "CT_DELETED",
      "kind": "DELETED",
      "detail": "...",
      "warn_only": false,
      "enforcement": "block",
      "blocks": true,
      "entries": [{"id": "authorization", "requirement": "...", "enforcement": "block"}],
      "base_path": "tests/test_authorization.py",
      "head_path": "tests/test_authorization.py",
      "dedup_key": "sha256:..."
    }
  ],
  "policy_changes": [
    {
      "rule_id": "CT_POLICY_WEAKENED",
      "kind": "ENFORCEMENT_LOWERED",
      "entry_id": "authorization",
      "nodeid": null,
      "enforcement": "block",
      "blocks": true,
      "detail": "entry 'authorization' goes from block to warn",
      "dedup_key": "sha256:..."
    }
  ],
  "errors": [],
  "notes": []
}
```

- `findings` has one item per test and rule. A test listed in several entries
  names them all in `entries`, and `enforcement` is the strictest of them.
- `dedup_key` is stable across runs: the rule and node ID (for a policy
  change, also its kind and entry).
- `errors`: `{path, side, message, blocks}` for a test file that cannot be
  parsed, or a base config that cannot be read.
- `enforced` is `false` when the base has no valid policy. Nothing fails the
  run then: a section the head adds applies to the pull requests after this
  one merges (`notes` says so), and an unreadable base config is in `errors`.

**Changing a protected test on purpose.** A pull request that deletes a
`block` test, or removes it from the policy, fails until a maintainer accepts
it: run `pr-review` with `--critical-tests-advisory` for that pull request,
for example when a maintainer adds a label (labels need triage or write
access), or merge with the repository's own bypass for required checks.

```yaml
on:
  pull_request:
    types: [opened, synchronize, reopened, labeled, unlabeled]
# ...
      - name: Hefesto PR review
        env:
          GITHUB_BASE_REF: ${{ github.event.pull_request.base.ref }}
          GITHUB_SHA: ${{ github.event.pull_request.head.sha }}
          APPROVED: ${{ contains(github.event.pull_request.labels.*.name, 'critical-tests-approved') }}
        run: |
          args=()
          if [ "$APPROVED" = "true" ]; then args+=(--critical-tests-advisory); fi
          hefesto pr-review "${args[@]}" > findings.json
```

The workflow templates in `examples/github-actions/` fetch the full history
(`fetch-depth: 0`), which the merge-base needs.

`hefesto.critical_tests.review.review_critical_tests(repo, base, head="HEAD")`
is the same check as a function: it returns a `CriticalTestsReview`
(`enforced`, `findings`, `policy_changes`, `errors`, `notes`, `blocking`,
`to_dict(advisory=False)`), or `None` when no config has the section. It sets
no exit code and prints nothing.

## Changed and renamed test files

`hefesto.critical_tests.git_diff` is the git side, used by `pr-review`:

- `merge_base(repo, base_ref, head_ref="HEAD")` returns the commit to compare
  against (`git merge-base`).
- `changed_files(repo, base, head)` runs `git diff -z --name-status -M
  --no-ext-diff` and returns `FileChange(status, old_path, new_path,
  similarity)` with status `ADDED`, `MODIFIED` (also type changes),
  `DELETED_FILE` or `RENAMED`. `-M` is passed explicitly, so a
  `diff.renames=false` setting does not hide renames. Paths with spaces, tabs or
  non-ASCII characters are kept as-is (`-z`).
- `pair_test_files(changes, mapped_paths)` returns `(base_path, head_path)` for
  each mapped test file the diff touched. A renamed file pairs the old path with
  the new path, so its tests are compared by content instead of being reported
  as `DELETED`. `head_path` is `None` for a deleted file. Untouched and added
  files are left out.
- `read_file_at(repo, ref, path)` returns the file's text at a commit, or
  `None` when it does not exist there. It is read as Python source: the
  encoding its coding line declares (PEP 263), else UTF-8; bytes that still do
  not decode make the parser report the file instead of crashing the read.
  `read_bytes_at` returns the raw bytes. A file name that is not UTF-8 does not
  stop `changed_files`.

Rename detection is git's similarity score (50% by default). A rename that
also rewrites most of the file shows up as a deletion plus an addition, and
its tests are reported as `DELETED`. Mapped node IDs keep the base path: after
a rename, update `.hefesto.yaml` to the new path in the same pull request
(`pr-review` reports that as `CT_POLICY_MIGRATED`).

## Limits

- Python and pytest only.
- The comparator alone cannot tell a rename from a deletion; file renames are
  followed through `git_diff`, a test function renamed inside a file is still
  `DELETED`.
- It counts assertions; it does not judge whether a changed assertion is
  weaker.
- A test moved to another file without a git rename is `DELETED`, and so is
  its entry's test in the policy (`CT_POLICY_WEAKENED`).
- Hefesto parses test files with the Python it runs on. Run `pr-review` on a
  Python at least as new as the syntax your tests use: a head file it cannot
  parse fails the run for `block` entries, and a base file it cannot parse is
  reported and not compared.
- The policy is read from the base commit, so a pull request cannot relax it
  for itself. Changes to `.hefesto.yaml` should still require review (for
  example with CODEOWNERS and branch protection), because once merged they
  decide the next pull requests; `CT_POLICY_WEAKENED` makes such a change
  visible and, for `block` entries, fails the run.
- The guard only runs where `hefesto pr-review` runs and its exit code is
  required to merge (a required status check).

## Checking a range

`hefesto.critical_tests.check.check_critical_tests(repo, policy, base_ref,
head_ref="HEAD")` compares from the merge-base of `base_ref` and `head_ref`.
It reads each mapped test file the range touched on both sides (a renamed
file is compared at its new path), runs the comparator and returns a
`CheckResult`:

- `findings`: one `CriticalTestFinding` per change and per entry that lists
  the test, with `entry_id`, `requirement`, `enforcement`, `nodeid`,
  `rule_id`, `kind`, `detail`, `warn_only`, `base_path` and `head_path`.
- `errors`: `"path: message"` for a file that cannot be parsed on either side;
  the other files are still checked. `parse_failures` has the same failures as
  `ParseFailure(base_path, head_path, side, message, entry_ids)`.

It prints nothing and sets no exit code; `hefesto pr-review` adds the policy
source, policy integrity and the exit code (see above).

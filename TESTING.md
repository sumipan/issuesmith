# Testing policy

Tests protect contracts, not implementations. A test may pin "this input gives
this output and these side effects". It must not pin private helpers, call
order, source text, bytecode, or documentation wording.

## Principles

1. Pin behaviour, not implementation shape. Call the public interface and
   check its result or externally visible side effects.
2. Keep one source of truth. Derive expected values from source or config;
   do not copy them into tests.
3. Name tests after behaviour. Put issue and acceptance-criterion references
   in docstrings, not file or function names.
4. Fake only process boundaries: subprocesses, HTTP, clocks, and filesystems.
   Do not patch a private helper and assert its call arguments.
5. Put each repository-wide invariant in one convention test under
   `tests/conventions/`.
6. Remove a test in the same PR as the behaviour it protected. Verify a
   removal once in review instead of keeping a permanent absence test.
7. Keep test volume in check: at most one test per contract, new files under
   800 lines, and test lines no greater than source lines.
8. **Do not tolerate flaky tests.** A test that changes outcome on the same
   commit without a code change is defective—delete or rewrite it
   deterministically.
9. **Do not use elapsed time for pass/fail.** Inject fake clocks; synchronize
   concurrency with events or barriers, not sleeps in tests.

## Rules

| ID | Rule |
|----|------|
| T1 | Do not inspect source text or bytecode outside a justified convention test. |
| T2 | Do not assert documentation wording; checking forbidden-pattern absence is allowed in a convention test. |
| T3 | Do not keep permanent removal or absence checks. |
| T4 | Do not name test files or functions after issue numbers, acceptance criteria, or phases. |
| T5 | Do not assert private-helper calls; verify boundaries and results. |
| T6 | Do not snapshot structural counts or directory enumerations; public `__all__` is a contract and may be checked. |
| T7 | Do not import host-only vocabulary such as host labels, templates, Slack, or `jobs/` paths into this repository's tests. |
| T8 | Keep test files under 1,000 lines and split them by target module. |
| T9 | Do not add characterization tests that freeze current behaviour before a change; write one test per acceptance criterion. |
| T10 | Do not copy complete string constants from external packages; import a public constant or check only a stable distinguishing fragment. |
| T11 | When removing behaviour, list the tests that pin it and remove or rewrite them in the same PR. |
| T12 | There is no coverage floor. CI only reports coverage. Do not add tests only to raise the coverage number. |
| T13 | Do not wait on real time (`sleep`, positive timeouts on `join`/`wait`/`result` used as the pass condition, or wall-clock deltas) in tests. |
| T17 | Do not fix flaky tests by extending waits, adding retries, or looser timeouts; delete or rewrite with fakes. |

## Flaky tests

A flaky test passes and fails on the same commit. Default action is deletion.
Do not lengthen waits, add retries, or replace `sleep` with equivalent delays.
Rewrites must use injected clocks and faked processes so outcomes are
deterministic.

## Time and concurrency

1. Pass or fail must not depend on how fast the machine is. A wait may only be
   a safety net: wait on an explicit signal (an event, a barrier, a file the
   fake task creates when it has started) with a generous upper bound, then
   assert on the state, never on the elapsed time.
2. A polling predicate must treat "not there yet" as false; it must not raise
   (for example reading a file that does not exist yet).
3. Do not replace `time.sleep`, `time.time` or `time.monotonic` for the whole
   process. Inject the clock or sleep function into the object under test, or
   patch the name in the module under test only, so that other threads are not
   affected and not recorded.
4. A test must not leave threads or child processes running. Stop and join what
   the test started in a finalizer and assert that it stopped.
5. Test retry, backoff and interval logic with a fake clock and a recorded list
   of requested delays, not by waiting (the existing
   `monkeypatch.setattr(merge, "_sleep", sleeps.append)` in
   `tests/test_develop_merge_step.py` is the model).
6. Run a new test for concurrent or timed behaviour repeatedly before
   submitting it: `for i in $(seq 20); do pytest -q <file> || break; done`.
7. If a behaviour cannot be tested without real time, do not test it at this
   level; say so in the test module docstring.

`tests/conventions/test_no_real_time_waits.py` enforces point 3 and the `sleep`
part of T13.

## Removing tests

For each candidate, ask in order: what contract does it protect; does another
behaviour test already protect it; is the contract worth keeping. Delete when
in doubt because history remains in git. Rewrite only when the contract matters,
no behaviour test exists, and the rewrite is no longer than the original.

To find candidates, search `tests/` for the patterns the rules above forbid, for
example test files or functions named after issue numbers (T4), reads of source
text (T1), or patches of private helpers (T5).

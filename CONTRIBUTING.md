# Contributing

Thanks for wanting to help. This is a small, focused tool: **use DeepSeek as the model behind
Claude Code**. Changes that sharpen that are very welcome; changes that broaden the scope
probably belong in a fork.

## Getting set up

```bash
git clone https://github.com/kenillakhani/deepbridge.git && cd deepbridge
./scripts/setup.sh                            # .venv + deps (incl. dev tools) + Chromium
PYTHONPATH=. python -m pytest tests/ -q       # a few seconds, fully offline
```

You do **not** need DeepSeek credentials, a browser, or a network connection to run the test
suite. Tests build a real proxy around a scripted fake client, so everything is exercised
offline. If you want to run the real thing:

```bash
./bin/deepbridge setup
./bin/deepbridge start --foreground           # logs on your terminal
```

> Run `deepbridge start` from a **normal terminal**, not from inside a Claude Code session.
> It rewrites `ANTHROPIC_BASE_URL`, which would switch the provider for the session running
> the command. The CLI detects this and refuses, but it's worth knowing why.

## Before you open a PR

```bash
PYTHONPATH=. python -m pytest tests/ -q                    # everything passes
for f in tests/test_*.py; do PYTHONPATH=. python -m pytest "$f" -q; done   # each file alone
python -m pyflakes src/ config/ tests/ scripts/             # must print nothing
shellcheck --severity=warning install.sh scripts/*.sh bin/deepbridge
```

The per-file run matters: the suite can pass as a whole while an individual file silently
depends on another having run first. CI enforces all four.

`pyflakes` is the only Python linter here, deliberately: it reports what is *wrong* —
undefined names, unused imports, shadowed definitions — and has no style opinions, so it
cannot reject a PR over formatting. A finding is a defect, not a preference. It is pinned in
`requirements-dev.txt` so your run and CI's agree.

The split matters: `requirements.txt` ships inside the release tarball and `setup.sh` installs
it on every user's machine, so the test runner and linter live in `requirements-dev.txt`
instead. `setup.sh` installs that file only when it exists — and `build-release.sh` deletes it
from the tarball — so a checkout gets the dev tools and a user's install stays runtime-only.

## What makes a good PR here

**Say what you actually verified.** Much of this codebase exists because a plausible-looking
fix turned out to be wrong against the live endpoint. "Tests pass" and "I ran it against real
DeepSeek and saw X" are very different claims — please distinguish them.

**Fix causes, not symptoms.** A few examples of the difference, all real:

- Streaming looked broken because `resp.text` blocks until the whole body arrives. The fix was
  a streaming read, not a smaller chunk size.
- The first token took 7s because DeepSeek honours `Accept-Encoding: gzip` and a compressed
  stream can't be decoded incrementally. The fix was `identity`, not a longer timeout.
- The model kept re-running a tool it already had results for because the prompt only ever
  explained how to *call* tools. The fix was a result-oriented reminder, not a retry.

**Add a regression test for anything you fix.** Ideally one that fails against the old code —
that's the only way to know the test tests the bug.

**Match the surrounding style.** Comments here explain *why*, and especially why the obvious
approach was wrong. If a line looks strange, there's usually a reason and it should be written
down.

## Things to be careful with

| Area | Why |
|---|---|
| `src/network/transport.py` | Threads + Playwright. Playwright objects belong to the thread that made them, and results are routed per-call for a reason (a shared queue mis-delivered them). |
| `src/proxy/tool_protocol.py` | The parser has non-obvious cases: two calls to the same tool, a value containing the tool's own close tag, exact-whitespace `Edit`. Read the tests before changing the scanning logic. |
| `parent_message_id` | DeepSeek validates it as a u32 **integer**. Stringifying it 422s the next turn. |
| `~/.claude/settings.json` | Writes are atomic, back up first, and restore whatever was there before (which may be someone else's auth proxy). Don't simplify this. |
| Prompt text | The footers and tool descriptions are tuned against live behaviour. Changing wording changes reliability — please measure over several runs, not one. |

## Reporting a bug

`deepbridge doctor` output plus the relevant part of `deepbridge logs` is usually enough.
If it's a model-behaviour issue (wrong tool call, ignored instruction), run with
`DEEPSEEK_DEBUG=1` and include the prompt/reply from `data/debug/`.

**Please scrub before pasting** — debug dumps contain your full prompts, which means your
source code and `CLAUDE.md`. Never paste your `.env`.

## The pipeline

Two workflows, different triggers:

| | Trigger | Does |
|---|---|---|
| [`ci.yml`](.github/workflows/ci.yml) | every push to `main`, every PR | tests on macOS + Linux × Python 3.10/3.13, each test file also standalone, pyflakes, shellcheck, and a real install from a freshly built tarball that must then run `config` and the launcher |
| [`deploy.yml`](.github/workflows/deploy.yml) | a `v*` tag | validate the tag (semver, on `main`) → tests → build → verify no secrets → GitHub Release → mirror to the download host → verify the public URL |

CI runs on PRs from forks (no secrets, no write access). Deploy runs only on a tag, which
requires write access to this repository — that is why they are separate files.

### Versioning

**The git tag is the only source of truth.** There is deliberately no `VERSION` file in the
repo.

There used to be, and it was a trap: `build-release.sh` wrote it inside the CI runner so the
tarball was correct, but that change was never committed back — so the repo's copy only matched
the latest release if someone remembered to edit it by hand, and it silently drifted.

Now `build-release.sh` resolves the version itself:

| Situation | Version |
|---|---|
| CI passes it explicitly (from the tag) | `1.0.3` |
| You build on a tagged commit | `1.0.3` |
| You build on an untagged commit | `1.0.2-dev.86baac6` |
| No tags at all | `0.0.0-dev.<sha>` |

A `VERSION` file *is* generated into the tarball, so an installed copy can report itself
(`deepbridge version`). It is written at build time, never read from the repo — nothing to keep
in sync, so nothing can drift.

## Releases

Maintainers only: push a tag and CI does the rest.

```bash
git tag v1.0.3 && git push origin v1.0.3
```

`.github/workflows/deploy.yml` runs the tests, builds the tarball, verifies it ships no
secrets, publishes a GitHub Release, then mirrors the assets to the download host and checks
the published URL as an anonymous user. Nothing is built or uploaded by hand, so a release
cannot come from an untested commit or a dirty working tree.

The mirror step needs two repository secrets (**Settings → Secrets and variables → Actions**):

| Secret | |
|---|---|
| `AWS_ACCESS_KEY_ID` | An IAM user limited to `s3:PutObject` on the release bucket |
| `AWS_SECRET_ACCESS_KEY` | |

Optional repository *variables*: `S3_BUCKET`, `AWS_REGION` (defaults are baked in).

Without them the release still succeeds — it just isn't mirrored, so a fork can build a
release without any credentials. These secrets are safe in a public repo because
`pull_request` runs from forks **cannot read secrets**, and `deploy.yml` only triggers on a tag
push, which requires write access to this repository.

Grant the IAM user the minimum it needs, not `AmazonS3FullAccess`:

```json
{
  "Version": "2012-10-17",
  "Statement": [{
    "Effect": "Allow",
    "Action": ["s3:PutObject"],
    "Resource": "arn:aws:s3:::deepbridge-releases/*"
  }]
}
```

## Scope

Deliberately **not** in scope:

- Other clients (opencode, Cursor, generic OpenAI tools). An earlier version had an
  OpenAI-compatible endpoint; it was never properly tested, so it was removed rather than
  left as a claim we couldn't back.
- Other backends. This is a DeepSeek adapter.
- Anything that needs a paid API key — the entire point is that this doesn't.

## License

By contributing you agree your work is licensed under the [MIT License](LICENSE).

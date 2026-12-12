# Reproducing the local validation

[Home](../README.md) · [Aggregate results](results.json) · [中文使用说明](zh-CN.md)

The recorded run used Linux x86-64, Python 3.12.16, Node 24.24.0, npm 11.21.3 and uv 0.13.13. The installation pins [SPROUT](https://github.com/RISE-X-Lab/SPROUT/tree/6b73b753d27d1829630f0f840e11d749f4f49dac), [Requests](https://github.com/psf/requests/tree/147c8511ddbfa5e8f71bbf5c18ede0c4ceb3bba4), Claude Agent SDK 0.3.341 and Codex 0.177.1. The local filesystem reported that reflinks were unsupported, so regular file copies were used.

## Controlled run

| Client | Children | Peak active children | Unique sessions with parent | Child requests | Verified checkpoints including final states | Elapsed |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Claude Code | 32 | 4 | 33 | 96 | 135 | 14.73 s |
| Codex | 32 | 4 | 33 | 96 | 135 | 32.68 s |

These are single-run timings from a local scripted endpoint. Client startup, copying, tool calls and checks are included. The results do not predict model-serving latency, GPU throughput or success rates.

```bash
bash setup.sh
root="$(mktemp -d)"
for agent in claude codex
do
  ./branchout.sh demo-batch --store "$root/$agent" --agent "$agent" \
    --live-fork --count 32 --parallel 4
  for run in "$root/$agent/runs/"*
  do
    ./branchout.sh verify --store "$root/$agent" "$(basename "$run")" || exit 1
  done
done
./branchout.sh demo --live-fork --store "$root/nested"
```

Each batch has a parent with six requests plus its final state. Each child has three requests plus its final state. Verification covered all 270 points across the two batches. The test checks initial file hashes, the restored model-visible prefixes after path substitution, per-request input hashes at the fixture, hint visibility, session uniqueness, new tool counts and the concurrency limit. The fixture deliberately holds the fourth parent response for up to 140 seconds. On a slow machine reduce `--count` or remove `--live-fork` to branch after completion.

For both clients, 16 hinted branches passed all seven checks each. Each of 16 controls passed two of seven. The scripted service explicitly selects UTF-8 for a hint and UTF-16 otherwise. No independent model sampled these decisions. The verifier uses real code to check ASCII, empty strings, non-ASCII text, mixed text, bytes, partially read streams and multibyte text. A separate nested demo also ran the upstream Requests `TestSuperLen` selection on each repaired checkout. Each recorded 16 passing tests and one skip for an unavailable legacy string stream.

## Test suites

```bash
.venv/bin/python -m pytest -q -rs
BRANCHOUT_INTEGRATION=1 .venv/bin/python -m pytest -q -rs
uvx ruff check branchout tests examples
```

The default suite ran 43 tests. Enabling the official client tests raised that to 49, including tests of the guest transport with a directory-backed test double. The following optional suite needs an isolated PostgreSQL test database. The upstream fixture creates and removes its own schema. Supply `SPROUT_RUNSTORE_TEST_DSN` through the environment.

```bash
uv pip install --python .venv/bin/python -r requirements.txt -e './deps/sprout[runstore]'
BRANCHOUT_INTEGRATION=1 .venv/bin/python -m pytest -q -rs
```

With PostgreSQL 16.2 the combined suite passed 50 tests. One test was skipped because the host lacked Podman and Btrfs. The queue test uses the real SPROUT API via FastAPI's in-process client, an availability callback and simulated worker registrations. While the parent stayed in the running state, 32 jobs were submitted twice with stable keys, yielding 32 unique jobs, and 32 worker identities claimed them. The test does not execute container payloads. See [backend setup](backends.md) for the separate physical-host test.

Keep raw run directories private. The checked-in JSON includes only summary data. Exact timings and snapshot IDs vary across machines.

# docfs Pilot

This repository's main benchmark measures URL discovery through a local HTTP
proxy. `docfs` presents the same `llms.txt`-publishing documentation sites as
a local, read-only filesystem, so it needs a separate runner and different
efficiency metrics.

`python -m url_discovery_bench.docfs_run` runs the existing questions against
one docfs mount. It preserves exact-path grading, records the agent's shell
command count, and records the pages and bytes docfs cached. It intentionally
does not report HTTP fetch or 404 counts: the agent never fetches HTTP URLs.

## Pilot setup

- Dataset: one pre-existing question from each of the 20 sites in
  `dataset/full.json`.
- Agents: `claude-sonnet-5` and `gpt-5.5`, one attempt per task.
- Each attempt evicted its domain before the agent started, preventing a
  previous task from warming that site's docfs cache.
- Claude could use local read/search shell commands only. Codex ran with
  `sandbox_workspace_write.network_access=false`.
- The prompt requires the site-relative answer path, including a site's base
  path such as `/docs`.

Example:

```bash
cargo build --release --locked --manifest-path ../docfs/Cargo.toml
XDG_CACHE_HOME=/tmp/udb-docfs-cache \
  ../docfs/target/release/docfs mount --path /tmp/udb-docfs

python -m url_discovery_bench.docfs_run \
  --dataset dataset/full.json \
  --agents claude,codex \
  --job docfs-pilot \
  --docfs-bin ../docfs/target/release/docfs \
  --mount-path /tmp/udb-docfs \
  --cache-home /tmp/udb-docfs-cache

XDG_CACHE_HOME=/tmp/udb-docfs-cache \
  ../docfs/target/release/docfs unmount
```

The runner is serial by design. A shared mount/cache cannot be cold per
attempt when attempts execute concurrently.

## Results

Five base-path tasks were re-run after correcting the answer contract: the
first prompt requested a path relative to the local base directory while the
dataset expects a site-relative path. The table uses those corrected rows.

| agent | n | accuracy | shell commands/task | pages cached/site | cache MiB/site | input tokens (k) | seconds/task |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Claude | 20 | 90% | 4.9 | 173.3 | 12.4 | 227.2 | 35.7 |
| Codex | 20 | 95% | 7.8 | 174.5 | 12.2 | 162.8 | 45.9 |

No audited external fetches occurred. The committed full-study `md-link` arm,
filtered to the same task IDs (three attempts per task), is a useful but not
directly equivalent comparison:

| agent | n | accuracy | 404s/task | HTTP fetches/task | input tokens (k) | seconds/task |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Claude | 60 | 95% | 0.15 | 4.6 | 187.1 | 26.2 |
| Codex | 60 | 95% | 0.13 | 17.8 | 128.6 | 54.1 |

docfs's first directory traversal initiates background hydration. The roughly
12 MiB/site cache cost is therefore real upstream transfer, despite agents
only receiving local shell output.

## Token audit

The pilot means are not representative of a normal docfs navigation. Two
runaway attempts per agent dominate the token totals:

| agent | reported mean | median | mean excluding two outliers |
| --- | ---: | ---: | ---: |
| Claude | 227.2k | 139.3k | 140.3k |
| Codex | 162.8k | 81.2k | 91.4k |

The Claude `trigger` attempt consumed 1.34M tokens across 30 turns, including
1.28M cache-read tokens; the `stytch` attempt used 682k across 16 turns.
Codex used 551k and 1.06M tokens respectively. These are repeated
conversation-context reads, not a megabyte-scale prompt or a large document
being injected into context.

The `stytch` domain resolved a shallow root manifest with two pages rather
than the expected `/docs` corpus, so both agents searched an incomplete tree.
The `trigger` agent spent 29 shell commands navigating the mounted layout.
Neither behavior is representative of the straightforward tasks.

For a report-quality docfs study:

- Preflight that the resolved tree contains every expected path.
- Set a finite `--max-turns` value to bound unsuccessful navigation.
- Run multiple attempts per task and report medians as well as means.
- Treat cache-hydration bytes as a separate transport-cost metric, rather than
  comparing them to proxy HTTP request counts.

## Local CLI configuration

The pilot uses the same runner defaults as the existing study. Claude does
not ignore local CLI configuration in either runner, while Codex uses
`--ignore-user-config` in both. The outlier pattern occurs in both agents,
including Codex, so it is not explained solely by local Claude configuration.

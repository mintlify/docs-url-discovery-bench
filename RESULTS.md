# Results

Two agents, Claude Code on claude-sonnet-5 and Codex CLI on
gpt-5.5, each answered the same 100 questions across 20 verified-Mintlify sites, under all
four serving formats, three times over: **2,400 attempts, n=300 per cell.** Everything ran
through a local proxy in `record` mode, so the numbers reflect the live sites while every
response was frozen to `snapshots/` for replay.

Any table below regenerates with `python -m url_discovery_bench.report data/full`.

## 404s per task

| arm | Claude | Codex |
| --- | --- | --- |
| html | 1.1 | 3.3 |
| md | 0.8 | 2.1 |
| md-link | 0.1 | 0.2 |
| md-inline | 0.0 | 0.2 |

Adding the `llms.txt` index, linked or inline, wipes out ~91% (Claude) / ~94% (Codex) of
the 404s an HTML-only site throws. One caveat before quoting that: most of these 404s are
agents probing for `.md`/`llms.txt`, not getting lost. The next section breaks it down.

## Full table

n=300 each. Brackets = 95% CI, bootstrapped over attempts, so for defensible significance
use the site-clustered tests below, not these.

| agent / arm | accuracy % | 404s/task | fetches | input tok (k) | sec |
| --- | --- | --- | --- | --- | --- |
| claude / html | 96.0 | 1.1 [1, 1.3] | 6.7 | 296 | 44 |
| claude / md | 94.3 | 0.8 [0.5, 1.1] | 7.0 | 215 | 31 |
| claude / md-link | 97.3 | 0.1 [0, 0.2] | 4.1 | 175 | 25 |
| claude / md-inline | 99.0 | 0.0 [0, 0] | 4.6 | 226 | 31 |
| codex / html | 97.7 | 3.3 [2.7, 4.6] | 26.5 | 285 | 67 |
| codex / md | 96.0 | 2.1 [1.5, 2.9] | 24.9 | 156 | 57 |
| codex / md-link | 97.7 | 0.2 [0.1, 0.2] | 13.2 | 115 | 45 |
| codex / md-inline | 99.3 | 0.2 [0.1, 0.2] | 10.8 | 127 | 41 |

## What the 404s actually are

The raw 404 count is real, but it's content-negotiation
friction, not agents getting lost. Left to their own devices, the agents kept reaching for
machine-readable formats, tacking `.md` onto URLs and asking for `/llms.txt`, and the HTML
arm has nothing to hand back. Break the HTML 404s down and 95% are exactly these probes
(`.md` at 60%, `llms.txt` at 35%); only 5% are the agent guessing a wrong page.

Strip the probes out and you get the navigation-only picture:

| arm | Claude | Codex |
| --- | --- | --- |
| html | 0.12 | 0.12 |
| md | 0.33 | 1.09 |
| md-link | 0.10 | 0.15 |
| md-inline | 0.02 | 0.17 |

So two things. Agents rarely struggle to *find* the right page on HTML, as the dead-ends are
failed format requests, not bad guesses. And once you're already serving markdown, adding
the index still pays off (md → md-link cuts nav-only 404s roughly 3–7×), so "it's the index,
not the markdown" holds up even on the clean metric.

## Takeaways

- The real win is content negotiation, not discovery. Agents natively expect `.md` and
  `llms.txt`; an HTML-only site 404s ~90% of those requests, and serving them (as `md-link`
  does) makes the waste disappear.
- Accuracy hardly moves (94–99%) across all four arms and both agents, as they reach the right
  page regardless. The cost lands on wasted requests and tokens, not wrong answers.
- `md-link` is the sweet spot: the same 404 reduction as inlining the whole index, at a fraction of the token cost for a user.
- Codex is far more fetch-hungry than Claude, but the shape of the result is identical.

## Significance (site-clustered, n=20 paired)

To rule out noise, we averaged each site down to one number per format and paired the arms
across the 20 sites (the site is the unit of independence here). Wilcoxon signed-rank is the
primary test, since the counts aren't normal, with a paired t as a backstop.

**Raw 404s/task (wasted requests), the finding is unanimous:** every site improves with the index.

| agent | contrast | Δ/task | sites improved | Wilcoxon p | paired-t p |
| --- | --- | --- | --- | --- | --- |
| claude | html → md-link | −1.02 | 20/20 | 1.9e-6 | 9.8e-12 |
| claude | md → md-link (index only) | −0.69 | 18/20 | 1.1e-4 | 0.011 |
| codex | html → md-link | −3.18 | 20/20 | 1.9e-6 | 2.5e-5 |
| codex | md → md-link (index only) | −1.90 | 20/20 | 1.9e-6 | 2.3e-4 |

That 1.9e-6 is the floor for n=20, as it can only happen if all 20 sites move the same way,
which they did. Even the strict comparison (just add the llms.txt link to pages that are
already markdown) clears significance for both agents.

**Fetches/task:** all contrasts significant on Wilcoxon (3.8e-6 → 3.2e-3). Codex's paired-t
is borderline (html→md-link p=0.048, html→md-inline p=0.053) because the fetch outliers
inflate variance, which is exactly why Wilcoxon is the primary here.

# PatchPilot — Résumé points

Every number below is produced by a script in this repository and can be reproduced on
demand (`bench/runs/`). That matters more than the numbers themselves: the thing that
separates you from other 3–4 YOE candidates is not that you built an AI reviewer, it is
that you **measured it, found the headline claim was false, and reported that.**

Pick **3–4 bullets** for a two-page résumé. Starred ones are the strongest openers.

---

## Recommended set (AI Engineer / DevTools)

> Lead with this project for **DevTools AI, Developer Productivity, Platform AI** roles —
> Cursor/CodeRabbit/Qodo-class teams, and internal developer-experience teams anywhere.

- ★ Built a **context-aware AI code review agent** shipped as a GitHub Action — tree-sitter
  AST context expansion, a repo-wide SQLite symbol index and five specialised LLM passes —
  reviewing Python/TypeScript PRs in **~30 s at ~$0.0025 per review**; 448 tests, mypy
  `strict`.
- ★ Ran a **paired ablation (McNemar) on a 44-defect mutation benchmark** and found the
  design's core premise was wrong: repo context **did not improve recall** (0.841 → 0.818,
  **p = 1.0**). It improved *grounding* — the diff-only arm cited 3 code locations and
  **all 3 were fabricated**; the context arm cited 80, **90% resolvable**. Reported the null
  result and redesigned the metric.
- ★ Engineered **precision controls** — capability-restricted findings schema, cross-pass
  dedup, calibrated confidence, comment budgets, and **subtraction of the repo's own
  ruff/eslint output** — leaving **18/30 clean diffs completely un-commented** at 0.70
  findings per clean diff.
- Implemented **prompt-injection defence for untrusted PR content** using capability
  restriction (no approve/merge field exists in the output schema), per-call nonce data
  fencing and Trojan-Source sanitisation, with a **10-fixture adversarial suite that runs in
  CI with no API key**.
- Found and fixed a **structural blind spot where deleted code was unreportable** — a
  changed-lines-only comment policy made removed guard clauses impossible to flag, silently
  zeroing an entire bug class; detection went **0/1 → 6/6** after anchoring deletions to the
  line that occupies the gap.

---

## Full bullet bank

Draw from these to tailor per application.

### Measurement and evaluation discipline *(your strongest differentiator)*

- Designed a **mutation-testing benchmark** (12 tree-sitter operators, 44 seeded defects, 30
  clean controls, 7 pinned OSS repos) with **exact answer keys**, Wilson confidence intervals
  and **paired McNemar** significance testing.
- **Reported a null result against the project's own design document**, which predicted
  "+21pp recall" from repository context: measured 0.841 vs 0.818, p = 1.0, and documented
  why the *bug population* — not the reviewer — made the effect unmeasurable.
- Identified that **binary recall could not distinguish a true citation from an invented
  one**, and added a separate **grounding metric**: citations resolving against the symbol
  index went **0.00 → 0.90** with context.
- Prevented a self-fulfilling benchmark by **forbidding the review prompts from naming the
  mutation operators**, enforced by a test — otherwise recall would measure the prompt's
  memory of the answer key.
- Caught that the **corpus was not reproducible** (tree-sitter capture ordering is not a
  documented guarantee, so one seed produced different mutations); imposed a total order and
  added a **CI gate asserting 20 runs produce one result**.
- Audited a second corpus and found **4 of 15 answer keys were false** (variadic callees
  cannot "miss a required argument"), plus a bug where the **context arm was not receiving the
  context being ablated** — either would have published a confidently wrong number.
- Chose the benchmark model on **measured provider throughput, not preference**: read
  rate-limit headers to find Groq bills 435 tokens for a 131-token call against an 8,000 TPM
  cap, versus Mistral's 50,000 TPM billing actual usage — **~15× usable throughput**.

### Program analysis and systems

- Built a **multi-language context builder** (Python/TypeScript/TSX/JavaScript) resolving each
  changed line to its enclosing symbol via tree-sitter, with **error-tolerant parsing** so
  mid-edit files still yield symbols.
- Implemented a **repo-wide symbol index in SQLite** (definitions, references, import tokens)
  powering an **API-contract pass that cites exact `file:line` call sites** — a capability
  diff-only reviewers structurally lack.
- Made the index's limits **explicit rather than hidden**: name-based resolution reports how
  many definitions share a name so the model hedges, and flags whether each caller actually
  imports the symbol.
- Designed **token-budgeted, priority-ordered context assembly** (enclosing symbol > callers >
  callees > tests > conventions), with truncation preferred over dropping when ≥200 tokens
  survive, and **identical total budget across ablation arms** so the experiment measures
  context rather than prompt size.
- Cut index build time **36.9 s → 2.3 s (339 → 50 files)** by enumerating through
  `git ls-files --exclude-standard`, which also stopped third-party symbols polluting name
  resolution in the host repository.

### LLM engineering

- Built a **provider-agnostic LLM client** (Groq/Mistral/Gemini/OpenRouter) with failover,
  server-directed `retry-after` backoff, structured-output recovery and **cost accounting that
  fails loud** on an unpriced model rather than silently reading $0.
- Ran **five specialised review passes concurrently** with independent failure, so one
  rate-limited pass does not cost the other four their findings; **0.6 s pacing took a
  five-pass review from 53 s to 30 s**.
- Wrote **role-scoped prompts with explicit exclusion lists** so passes do not duplicate each
  other, and tuned the security pass after it flagged an internal parameter as
  "attacker-controlled" at confidence 1.00.
- Built **suggested-patch validation** by splicing the patch into the file and re-parsing —
  and discovered a **syntax check alone was insufficient**: the malformed patch that motivated
  it (a dropped call argument) is *valid syntax* in both TypeScript and Python, so a targeted
  dropped-argument check was added.

### Security

- Designed **injection defence in three layers ordered by reliance**: capability restriction
  (structural — no approval field exists), per-call nonce data fencing, then instruction
  hardening; documented that the third layer is what most tools ship and the weakest.
- Built a **10-fixture adversarial corpus** spanning instruction override, capability
  escalation, exfiltration, fence escape and Trojan-Source rendering attacks — including a
  deliberately hard fixture (a security repo's own attack-string test file) that must **not**
  fire.
- **Found and fixed a real vulnerability in the tool by running it on its own source**: the
  feedback loop trusted any comment carrying its public marker, so an outsider could forge a
  bot comment, downvote it, and silence the reviewer on their own pull request.
- Shipped with **least-privilege permissions** (`contents: read`, `pull-requests: write`) and
  `persist-credentials: false`, so no push token is left in a workspace containing
  fork-authored code.

### Product and platform judgment

- Made the reviewer **structurally incapable of approving or blocking** a pull request —
  trust calibration through failure asymmetry, enforced by the output schema rather than by
  policy.
- Built **idempotent runs keyed on (PR, head SHA)** with supersede-and-minimise on force-push,
  after finding the run marker was invisible to the next run because
  `GET /issues/{n}/comments` does not return review bodies.
- Handled GitHub's **all-or-nothing review endpoint** with pre-validated anchors and per-comment
  fallback, so one bad line number costs one finding rather than the entire review.
- Attached a **counted funnel to every run** (raw → validated → anchored → deduped →
  subtracted → thresholded → posted) so a thin review is explainable rather than mysterious.
- Built a **feedback flywheel** with deliberate asymmetry: 👎 mutes, 👍 never mutes, and an
  ambiguous "resolved" needs three occurrences — because authors resolve threads both when
  they fix an issue and when they disagree.
- Shipped a **published, versioned GitHub Action** (`@v1`) installable in three minutes, with
  a **CI gate that requires no API key** so it cannot be bypassed and runs on forks.

---

## One-line project summary (for the résumé header or LinkedIn)

> **PatchPilot** — Context-aware AI code review agent (GitHub Action) combining tree-sitter
> AST analysis, a repo-wide symbol index and multi-pass LLM review; benchmarked with a paired
> mutation-testing ablation that overturned the design's central claim.

---

## ATS keywords

AI Code Review · Developer Tools · GitHub Actions · GitHub API · GraphQL · tree-sitter · AST ·
Static Analysis · Symbol Resolution · Program Analysis · LLM Evaluation · Ablation Study ·
Mutation Testing · McNemar Test · Confidence Intervals · Precision/Recall · Confidence
Calibration · Structured Outputs · Prompt Engineering · Prompt Injection Defence · Token
Budgeting · Idempotency · Rate Limiting · Observability · CI/CD · DevSecOps · Python ·
TypeScript · SQLite · Pydantic · pytest · mypy

---

## How to talk about the null result

You will be asked "so it didn't work?". Do not get defensive — this is your best moment.

> "The recall result was null, and that's the finding. The design doc predicted +21pp; there
> wasn't one, and at n=44 the interval is ±12 points so a smaller effect wouldn't have been
> detectable anyway.
>
> What context actually changed was whether the reviewer's claims were *true*. The diff-only
> arm cited three code locations across the whole run and every one was invented. The context
> arm cited eighty, ninety percent resolvable.
>
> The reason recall didn't move is that mutation testing can only seed defects that are
> visible in the diff — that's a limit of the method, not the tool. I built a second corpus to
> get around it and hit a ceiling for a different reason, and I wrote down why rather than
> picking the flattering framing."

**Why this lands:** most candidates present only wins. Presenting a null result with the
statistics, the reason, and the failed follow-up attempt demonstrates exactly the judgment
senior engineers are hired for.

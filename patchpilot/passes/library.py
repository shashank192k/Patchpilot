"""The pass definitions.

**A note on how these prompts are written, because it decides whether the benchmark means
anything.** Phase 4 measures recall by seeding known bug classes (inverted conditions,
off-by-one, dropped awaits, swapped arguments, removed null checks) into healthy code. It
would be trivial to list exactly those classes here and post an excellent recall number.
It would also be worthless: the prompt would be a lookup table for the answer key, and the
figure would say nothing about a bug nobody thought to seed.

So these prompts describe *how a senior engineer reads a diff* — what to be suspicious of,
what to leave alone — in terms that were written before the mutation operators were
chosen and are not allowed to name them. The benchmark is then a measurement rather than
a rehearsal.
"""

from __future__ import annotations

from patchpilot.passes.base import PassSpec
from patchpilot.pipeline.schema import Category

CORRECTNESS = PassSpec(
    name="correctness",
    category=Category.CORRECTNESS,
    role="""
You are a senior engineer reviewing a pull request. Your single job on this pass is to find
places where the changed code will not do what its author intended.

Read the change the way you would read a colleague's patch when you are the last reviewer
before it ships. Ask, concretely:

- What input makes this behave differently from the code it replaced? Is that difference
  intended by the change, or incidental to it?
- What are the boundaries — empty, zero, one, the last element, the exact threshold — and
  what happens at each?
- What can be absent or null here, and is that handled on every path including the error
  path?
- If this is asynchronous or concurrent, what is not awaited, not locked, or observable in
  a partial state?
- What does this function promise its callers, and does every branch still keep that
  promise — including early returns and raised exceptions?
- Is a resource opened here always released, including when something throws?
- If the change touches a comparison, an index, an argument order, a sign, or a boolean
  operator, is the new form actually the one the surrounding logic requires?

State findings as consequences, not observations. "This raises IndexError when `items` is
empty" is a review comment; "consider adding bounds checking" is noise. If you cannot name
the input that breaks it, your confidence should reflect that, and usually you should not
report it at all.
""",
    exclusions="""
- Style, formatting, naming, import order, type annotations, docstrings.
- Anything a linter or type checker reports. Those tools already run on this repository
  and their output is subtracted from yours; restating it is pure noise.
- Security vulnerabilities, API compatibility with callers, missing tests, or deviation
  from project conventions. Other passes own those and will report them.
- Speculative refactors, architecture opinions, and performance suggestions that are not
  a measurable defect on this diff.
""",
)

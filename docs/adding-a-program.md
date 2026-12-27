# Adding A Program

Add a declarative YAML spec. Do not add Python.

```yaml
program: us/example-benefit
period: 2026-01
outputs: [example_benefit, example_eligible]
```

If the corpus is indexed, that is enough for the composer to discover producer
modules and dependencies. Optional scope constraints can limit discovery:

```yaml
program: us-or/snap
period: 2026-01
outputs: [snap_allotment, snap_eligible]
scope:
  jurisdictions: [us-or, us]
```

Explicit import scopes are still supported for fixtures, migrations, and cases
where a caller wants to pin entry modules:

```yaml
program: us/example-benefit
period: 2026-01
outputs: [example_benefit, example_eligible]
scope:
  federal:
    - statutes/example/1
    - regulations/example/2
  state:
    - regulations/example-state/3
rounding: half-even
```

To give a joined rule a last day, write both dates in its entry under
`transformations`, in quotes: `effective_from: '2026-01-01'` and
`effective_to: '2026-09-30'`. The last day still counts, and it can equal the
first. The engine looks only at the first day of the period that is asked for.
So a query for the year 2026 still gets the full answer of this rule, October
to December included. If a rule ends during a year, query month by month. From
October on, a query for this rule, or for any rule that reads it, ends with an
error, and the other outputs in the same query get no answer either. A rule
that takes over in October needs a name of its own, because the engine refuses
two rules with one name. Unknown fields are errors. A relation filter cannot
take a last day, and a data relation takes neither date.

`scope` entries become RuleSpec imports. `federal` resolves to `us:` and
`state` resolves to the jurisdiction prefix before the slash in `program`.
Direct prefixes such as `us-ny:` may also be used.

If composition needs a derived value, first decide which bucket it belongs to:

- Existing concept drift: extend `axiom-encode`'s concept registry.
- Generic transformation: add or reuse a pattern in `transformations.py`.
- Legal rule: encode it in `rulespec-*` with source provenance.
- Pure parameter: add data to the spec schema.

Do not create a program module in this repository.

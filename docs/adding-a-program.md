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

`scope` entries become RuleSpec imports. `federal` resolves to `us:` and
`state` resolves to the jurisdiction prefix before the slash in `program`.
Direct prefixes such as `us-ny:` may also be used.

If composition needs a derived value, first decide which bucket it belongs to:

- Existing concept drift: extend `axiom-encode`'s concept registry.
- Generic transformation: add or reuse a pattern in `transformations.py`.
- Legal rule: encode it in `rulespec-*` with source provenance.
- Pure parameter: add data to the spec schema.

Do not create a program module in this repository.

## Start dates

A transformation may leave out `effective_from`. The joined rule then applies on
the days on which every rule and parameter that its formula names has a version,
so the spec does not state a date of its own:

```yaml
transformations:
  - pattern: any_of
    name: example_eligible
    dtype: Judgment
    conditions: [old_route_eligible, new_route_eligible]
```

If `new_route_eligible` starts on 2026-03-01, `example_eligible` starts there
too. A gap in an input is a gap in the join. Facts that the caller supplies and
data relations set no limit; a join that names nothing else starts on
0001-01-01, as the corpus writes a rule without a start. State `effective_from`
only when a source gives the join its own start.

Composition fails when the inputs have no day in common. It also fails when the
predicate of a `derived_relation` has a gap: the engine reads one version of a
derived relation, and it does not use that version's dates.

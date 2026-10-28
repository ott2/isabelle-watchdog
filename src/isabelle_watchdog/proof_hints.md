# Proof hints: keeping Isabelle steps inside the watchdog budget

When `isabelle-build` reports `LOOP`, `TIMEOUT` or `STUCK` on a line, the cause
is usually one of the following.

Gathered from proof work under Isabelle2025-2. Most of it is about how the
proof methods search, which changes slowly; the lemma names (item 10, the
arithmetic aside) are what a new release is likeliest to move, so check them
against the release your build ran — its record names it, in
`isabelle.identifier`.

1. **Many small steps, not one big one.** Break a slow `auto`/`blast` into named
   `have`s closed by `simp`/`rule`. Do case splits in Isar
   (`proof (cases …)`), not inside the method. Prove a repeated pattern once as a
   lemma.
2. **`using` is not application.** A fact chained into `simp`/`blast` is
   rewritten and searched, not applied. Set equations (`{a,b,c} ∩ X = {a}`) as
   facts are especially costly. Apply them with `OF`, or first derive the
   literal you need (`have "c ∉ X"`), then pass that.
3. **No `unfolding d_def by blast` on quantified definitions.** Write a
   destruction rule once (`dD: "d … ⟹ X ⊆ V ⟹ P X ⟹ …"`) and use
   `dD[OF …]`.
4. **No guessed `metis`.** Use `by (rule lemma[OF …])`. Apply an `obtains`
   lemma with `rule`/`blast` on an explicit instance, not `elim` (its first
   premise is rarely an elimination premise).
5. **Quantify over tuples explicitly.** Write `∀a b. (a,b) ∈ S ⟶ …`, not
   `∀(a,b)∈S. …`. Bounded `case_prod` quantifiers stall `fastforce`/`blast`.
   For lists of tuples, `∃r∈set rs. fst r …` also works.
6. **`finite_subset` inside automation loops.** Give it explicitly:
   `finite_subset[OF sub fin]` (subset first).
7. **`simp` quirks.**
   - It will not use `a ≠ c` to prove `c ≠ a`; close such side goals with
     `auto`/`blast`.
   - It uses earlier premises to rewrite later ones, so list facts like
     `distinct […]` first.
   - It may rewrite a fact such as `S = {}` into another form, after which it no
     longer rewrites the goal. Use `unfolding e` instead.
8. **Trim before switching methods.** On goals about explicit sets, try
   `simp del: insert_iff` or `blast` (which does no rewriting) before anything
   heavier.
9. **`moreover` takes the current fact.** A plain `have` between `moreover`s
   replaces it, and the error appears only at `ultimately`. Put auxiliary facts
   above the chain, or name all facts and finish with `using a b c`.
10. **Names.** Isar keywords (`with`, `then`, `using`, `next`, …) cannot be
    fact names; the error is reported one construct later. Check that a lemma
    name exists before relying on it (e.g. `zero_less_power_int`, not
    `power_int_pos`).
11. **Kill ≠ loop.** Replace the body with `sorry` to tell a slow step from a
    looping one. The reported line can lag under load, so check
    `grep "running for"` in the log. Find the cause rather than raising the
    timeout.
12. **Session layout.** One session per directory: a second session in the
    same `ROOT` needs `session S in "subdir" = …`, and `--session S` to build.
    Iterate on new material in a small session whose parent heap is already
    built.

Arithmetic aside: `x powi (-n)` with numerals needs
`power_int_minus inverse_eq_divide power_divide` added to `simp`. Shift
parity-dependent exponents (`(s + d) div 2`) once, in a lemma proved by
`presburger`.

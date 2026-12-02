"""Spanner GQL shape generator for the Millennium natural-language workload.

The quantified *subpath* binds ordered group arrays ``u``, ``e`` and ``v``.
Every predicate is kept inside MATCH ANY; this module is parser-unverified until
it is exercised against a real Omni instance.
"""
from millennium_queries import family, literal


def _kind(spec, edge):
    return literal(spec.edge_labels[edge - 1].lstrip(":").lower())


def _regex_condition(spec, template):
    """Exact regular-language predicate over ordered edge group array ``e``."""
    a, b, c = (_kind(spec, i) for i in (1, 2, 3))
    la, lb, lc = (literal(spec.node_labels[i].lower()) for i in (1, 2, 3))
    n = "ARRAY_LENGTH(e)"
    first, second, last = "ARRAY_FIRST(e).kind", "e[OFFSET(1)].kind", "ARRAY_LAST(e).kind"
    no_a, no_b, no_c = (f"ARRAY_LENGTH(ARRAY_FILTER(e, x -> x.kind <> {k})) = 0" for k in (a, b, c))
    in_abc = f"ARRAY_LENGTH(ARRAY_FILTER(e, x -> x.kind NOT IN ({a}, {b}, {c}))) = 0"
    # Destination labels are checked per transition class, not merely at s.
    label_a = f"ARRAY_LENGTH(ARRAY_FILTER(v, x -> x.label <> {la})) = 0"
    label_b = f"ARRAY_LENGTH(ARRAY_FILTER(v, x -> x.label <> {lb})) = 0"
    label_c = f"ARRAY_LENGTH(ARRAY_FILTER(v, x -> x.label <> {lc})) = 0"
    if template == 1:  # one a/b/c edge followed by c*
        return f"{n} >= 1 AND {first} IN ({a},{b},{c}) AND ARRAY_LENGTH(ARRAY_FILTER(e, (x,i) -> i >= 1 AND x.kind <> {c})) = 0"
    if template == 2:  # a*, including zero-hop alternative
        return f"{n} >= 1 AND {no_a} AND {label_a}"
    if template == 3:
        return f"{n} = 3 AND e[OFFSET(0)].kind = {a} AND e[OFFSET(1)].kind = {b} AND e[OFFSET(2)].kind = {c} AND v[OFFSET(0)].label = {la} AND v[OFFSET(1)].label = {lb} AND v[OFFSET(2)].label = {lc}"
    if template == 4:  # a*/b
        return f"{n} >= 1 AND {last} = {b} AND ARRAY_LENGTH(ARRAY_FILTER(e, (x,i) -> i < {n}-1 AND x.kind <> {a})) = 0 AND v[OFFSET({n}-1)].label = {lb}"
    if template == 5:
        return f"{n} >= 1 AND {in_abc}"
    if template == 6:
        return f"{n} >= 1 AND {no_a} AND {label_a}"
    if template == 7:  # nonempty subsequences of a,b,c
        return f"{n} BETWEEN 1 AND 3 AND (({n}=1 AND {first} IN ({a},{b},{c})) OR ({n}=2 AND (({first}={a} AND {second} IN ({b},{c})) OR ({first}={b} AND {second}={c}))) OR ({n}=3 AND {first}={a} AND {second}={b} AND {last}={c}))"
    if template == 8:
        return f"{n} = 2 AND {first} = {a} AND {second} IN ({b},{c}) AND v[OFFSET(0)].label = {la}"
    if template == 9:
        return f"{n} BETWEEN 1 AND 3 AND (({n}=1 AND {first}={a}) OR ({n}=2 AND {first}={a} AND {second} IN ({b},{c})) OR ({n}=3 AND {first}={a} AND {second}={b} AND {last}={c}))"
    if template == 10:
        return f"(({n}=1 AND {first}={c}) OR ({n}>=1 AND {first}={a} AND ARRAY_LENGTH(ARRAY_FILTER(e, (x,i) -> i >= 1 AND x.kind <> {b}))=0))"
    if template == 11:
        return f"(({no_b}) OR ({n}>=1 AND {first}={a} AND ARRAY_LENGTH(ARRAY_FILTER(e, (x,i) -> i >= 1 AND x.kind <> {b}))=0))"
    if template == 12:
        return f"{n} >= 2 AND {first}={a} AND {second}={b} AND ARRAY_LENGTH(ARRAY_FILTER(e, (x,i) -> i >= 2 AND x.kind <> {c}))=0"
    raise ValueError(f"Unknown template: {template}")

def _transition_labels(spec):
    a, b, c = (_kind(spec, i) for i in (1, 2, 3))
    la, lb, lc = (literal(spec.node_labels[i].lower()) for i in (1, 2, 3))
    # Filter one generated index array; this avoids a horizontal aggregate
    # consuming both e and v group variables in the same expression.
    return ("ARRAY_LENGTH(ARRAY_FILTER(GENERATE_ARRAY(0, ARRAY_LENGTH(e)-1), "
            "i -> NOT((("
            f"e[SAFE_OFFSET(i)].kind={a} AND v[SAFE_OFFSET(i)].label={la}) OR "
            f"(e[SAFE_OFFSET(i)].kind={b} AND v[SAFE_OFFSET(i)].label={lb}) OR "
            f"(e[SAFE_OFFSET(i)].kind={c} AND v[SAFE_OFFSET(i)].label={lc})))))" 
            " = 0")

def _constraint(spec, constraint, *, template=None, profile="complex", register_semantics="source"):
    """Benchmark-defined natural-language predicates over ordered group arrays."""
    integer = constraint in ("D4", "D5", "D6", "D10", "D11", "D12")
    scale = 1000 if integer and spec.name == "telecom" else 1
    r = format(float(spec.scalar_threshold) * scale, '.15g')
    r2 = format(float(spec.two_d_threshold) * scale, '.15g')
    gap = format(float(spec.end_gap) * scale, '.15g')
    rr = format(float(spec.range_threshold) * scale, '.15g')
    if profile not in ("simple", "complex") or register_semantics not in ("source", "intended"):
        raise ValueError("Invalid profile or register semantics")
    start_x = "s.x" if integer or register_semantics == "intended" else "CAST(s.x AS INT64)"
    start_y = "s.y" if integer or register_semantics == "intended" else "CAST(s.y AS INT64)"
    base = ["s.qm_id = @start_id", f"s.label = {literal(spec.node_labels[0].lower())}", "ARRAY_LENGTH(v) >= 1"]
    if constraint == "D1":
        if profile == "complex":
            base += [f"MAX(ABS(v.x-{start_x})+ABS(v.y-{start_y})) <= {rr}",
                     f"MAX(v.x+v.y)-MIN(v.x+v.y) <= 2*{r2}",
                     f"MAX(v.x-v.y)-MIN(v.x-v.y) <= 2*{r2}"]
        else:
            base += [f"GREATEST({start_x}+{start_y}, MAX(v.x + v.y)) - LEAST({start_x}+{start_y}, MIN(v.x + v.y)) <= 2*{r2}", f"GREATEST({start_x}-{start_y}, MAX(v.x - v.y)) - LEAST({start_x}-{start_y}, MIN(v.x - v.y)) <= 2*{r2}"]
    elif constraint == "D2":
        base += [f"MAX(ABS(v.x-{start_x})+ABS(v.y-{start_y})) <= {r2}", f"LOGICAL_AND(v.x <> {start_x})"]
        if profile == "complex":
            base.append(f"ARRAY_LENGTH(ARRAY_FILTER(v, z -> ABS(z.x-{start_x}) > {rr} OR ABS(z.y-{start_y}) > {rr})) = 0")
    elif constraint == "D3":
        # For |x-value|<=r, the intersection is [max(value)-r,
        # min(value)+r]. Keep horizontal MIN/MAX over plain fields: Omni
        # rejects lambda expressions as horizontal aggregation arguments.
        if profile == "simple":
            lo = f"GREATEST({start_x}, MAX(v.x))-{r}"
            hi = f"LEAST({start_x}, MIN(v.x))+{r}"
        else:
            lo = f"MAX(v.x)-{r}"
            hi = f"MIN(v.x)+{r}"
        base += [f"{lo} <= {hi}"]
        if profile == "complex":
            base.append(f"MAX(ABS(v.x-{start_x})) <= {rr}")
        # Only slot-3/repeated slot-3 consumers carry D3's endpoint guard.
        # Keep aggregates outside lambdas; these forms are accepted by Omni.
        if template == 3:
            base.append(f"{lo}+{gap} <= ARRAY_LAST(v).x")
        elif template in (7, 9, 10):
            c = _kind(spec, 3)
            base.append(f"(ARRAY_LAST(e).kind <> {c} OR {lo}+{gap} <= ARRAY_LAST(v).x)")
        elif template == 12:
            checked_min = "ARRAY_MIN(ARRAY_TRANSFORM(ARRAY_FILTER(v, (z,i) -> i >= 2), z -> z.x))"
            base.append(f"(ARRAY_LENGTH(v) <= 2 OR {lo}+{gap} <= {checked_min})")
    elif constraint == "D4":
        # Exact integer parameter elimination (fixes C1):
        # L = max(1, max_i |a_i - a_{i-1}|) must satisfy:
        #   1 <= R, L <= R, 2 * L <= |a_n - a_0|, and per-node start drift |a_i - a_0| <= R.
        # Simple deliberately has no monotonic predicate; complex adds non-decreasing adjacent values.
        delta = f"ABS(z.x-IF(i=0, {start_x}, v[SAFE_OFFSET(i-1)].x))"
        base += [f"1 <= {rr}",
                 f"ARRAY_LENGTH(ARRAY_FILTER(v, z -> ABS(z.x-{start_x}) > {rr})) = 0",
                 f"ARRAY_LENGTH(ARRAY_FILTER(v, (z,i) -> {delta} > {rr})) = 0",
                 f"2 <= ABS(ARRAY_LAST(v).x-{start_x})",
                 f"ARRAY_LENGTH(ARRAY_FILTER(v, (z,i) -> 2 * {delta} > ABS(ARRAY_LAST(v).x-{start_x}))) = 0"]
        if profile == "complex":
            base.append(f"ARRAY_LENGTH(ARRAY_FILTER(v, (z,i) -> z.x < IF(i=0, {start_x}, v[SAFE_OFFSET(i-1)].x))) = 0")
    elif constraint == "D5":
        startdiff = f"({start_x}-{start_y})"
        maxdiff = f"GREATEST({startdiff}, MAX(v.x-v.y))"
        mindiff = f"LEAST({startdiff}, MIN(v.x-v.y))"
        lo = f"GREATEST(1, {maxdiff}-{rr})"
        hi = f"LEAST({rr}, {mindiff}+{rr})"
        base += [f"ARRAY_LENGTH(ARRAY_FILTER(v, (z,i) -> ABS((z.x-z.y)-IF(i=0, {startdiff}, v[SAFE_OFFSET(i-1)].x-v[SAFE_OFFSET(i-1)].y)) > {r})) = 0",
                 f"{lo} <= {hi}",
                 f"({lo} <= LEAST({hi}, ARRAY_LAST(v).x-ARRAY_LAST(v).y-{gap}) OR GREATEST({lo}, ARRAY_LAST(v).x-ARRAY_LAST(v).y+{gap}) <= {hi})"]
        if profile == "complex":
            base.append(f"ARRAY_LENGTH(ARRAY_FILTER(v, z -> (z.x-z.y) < {startdiff})) = 0")
    elif constraint == "D6":
        # Eliminate the shared integer x to an interval for each possible
        # crossing index. No target enumeration is used (telecom R is 100000).
        n = "ARRAY_LENGTH(v)"
        before_bad = f"ARRAY_LENGTH(ARRAY_FILTER(GENERATE_ARRAY(0,i-1), j -> v[SAFE_OFFSET(j)].x < IF(j=0, {start_x}, v[SAFE_OFFSET(j-1)].x)))"
        after_bad = "ARRAY_LENGTH(ARRAY_FILTER(GENERATE_ARRAY(i+1,ARRAY_LENGTH(v)-1), j -> v[SAFE_OFFSET(j)].x > v[SAFE_OFFSET(j-1)].x))"
        # With the monotonicity violation filters below, the prefix maximum
        # is the old value and the suffix minimum is the final value. This
        # avoids REDUCE (unsupported by Omni) and any lambda horizontal agg.
        oldx = f"IF(i=0, {start_x}, v[SAFE_OFFSET(i-1)].x)"
        curx = "v[SAFE_OFFSET(i)].x"
        lastx = "ARRAY_LAST(v).x"
        lower = f"GREATEST(1, {oldx}, {curx}-{gap}, {lastx}-{gap})"
        upper = f"LEAST({rr}, {curx}, {lastx})"
        cross = (f"{oldx} <= {curx} AND {before_bad} = 0 AND "
                 f"{after_bad} = 0 AND {lower} <= {upper}")
        base += [f"{n} >= 1",
                 f"ARRAY_LENGTH(ARRAY_FILTER(GENERATE_ARRAY(0,{n}-1), i -> {cross})) > 0"]
        if profile == "complex":
            base.insert(-1, f"ARRAY_LENGTH(ARRAY_FILTER(v, z -> ABS(z.x-{start_x}) > {rr})) = 0")
    elif constraint == "D8":
        base += [f"({start_x} <> 0 OR ARRAY_LENGTH(ARRAY_FILTER(v, z -> z.x*z.y > 0)) = 0)"]
    elif constraint == "D9":
        base += [f"({start_y} <> 0 OR ARRAY_LENGTH(ARRAY_FILTER(v, z -> z.x <> {start_x})) = 0)"]
    elif constraint in ("D7", "D10", "D11"):
        pass
    elif constraint == "D12":
        base += [f"({start_x} <> 0 OR {start_y} <> 0 OR ARRAY_LENGTH(ARRAY_FILTER(v, z -> z.x*z.y > 0)) = 0)"]
    else:
        raise ValueError(f"Unknown constraint: {constraint}")
    if profile == "complex" and constraint in ("D7", "D8", "D9", "D10", "D12"):
        # Track syntactic slot registers M_0..M_3 (fixes C2):
        # Slot j updates M_j <- current and checks M_j >= M_{j-1} and M_j - M_0 <= R.
        # Repeating the same slot compares against M_{j-1}, NOT the previous hop's M_j.
        fields = (("x", start_x), ("y", start_y)) if constraint in ("D7", "D8", "D12") else (("x", start_x),)
        a_kind, b_kind, c_kind = (_kind(spec, idx) for idx in (1, 2, 3))
        for fld, s0 in fields:
            base.append(f"v[OFFSET(0)].{fld} >= {s0}")
            if template in (2, 5, 6) or template is None:
                base.append(f"ARRAY_LENGTH(ARRAY_FILTER(v, (z,i) -> i >= 1 AND z.{fld} < {s0})) = 0")
            elif template in (1, 10):
                base.append(f"ARRAY_LENGTH(ARRAY_FILTER(v, (z,i) -> i >= 1 AND z.{fld} < v[OFFSET(0)].{fld})) = 0")
            elif template == 4:
                base.append(f"ARRAY_LENGTH(ARRAY_FILTER(v, (z,i) -> i < ARRAY_LENGTH(v) - 1 AND z.{fld} < {s0})) = 0")
                base.append(f"ARRAY_LAST(v).{fld} >= IF(ARRAY_LENGTH(v) = 1, {s0}, v[SAFE_OFFSET(ARRAY_LENGTH(v)-2)].{fld})")
            elif template == 11:
                base.append(
                    f"ARRAY_LENGTH(ARRAY_FILTER(GENERATE_ARRAY(1, ARRAY_LENGTH(v) - 1), i -> "
                    f"v[SAFE_OFFSET(i)].{fld} < IF(ARRAY_FIRST(e).kind = {a_kind}, v[OFFSET(0)].{fld}, {s0}))) = 0"
                )
            elif template == 12:
                base.append(
                    f"ARRAY_LENGTH(ARRAY_FILTER(v, (z,i) -> "
                    f"(i = 1 AND z.{fld} < v[OFFSET(0)].{fld}) OR "
                    f"(i >= 2 AND z.{fld} < v[SAFE_OFFSET(1)].{fld}))) = 0"
                )
            elif template in (3, 8):
                base.append(f"ARRAY_LENGTH(ARRAY_FILTER(v, (z,i) -> i >= 1 AND z.{fld} < v[SAFE_OFFSET(i-1)].{fld})) = 0")
            elif template in (7, 9):
                base.append(
                    f"ARRAY_LENGTH(ARRAY_FILTER(GENERATE_ARRAY(1, ARRAY_LENGTH(v) - 1), i -> "
                    f"v[SAFE_OFFSET(i)].{fld} < IF("
                    f"(e[SAFE_OFFSET(i)].kind = {b_kind} AND e[SAFE_OFFSET(i-1)].kind = {a_kind}) OR "
                    f"(e[SAFE_OFFSET(i)].kind = {c_kind} AND e[SAFE_OFFSET(i-1)].kind = {b_kind}), "
                    f"v[SAFE_OFFSET(i-1)].{fld}, {s0}))) = 0"
                )
            else:
                raise ValueError(f"Unknown template: {template}")
            base.append(f"ARRAY_LENGTH(ARRAY_FILTER(v, (z,i) -> z.{fld}-{s0} > {rr})) = 0")
    return " AND ".join(base)

def _zero_hop(spec, constraint):
    label = literal(spec.node_labels[0].lower())
    if constraint in ("D4", "D6"):
        # Neither constraint has a consuming crossing/variation step.
        return "GRAPH cpq_graph\nMATCH ANY (s WHERE FALSE)\nRETURN 1 AS hit\nLIMIT 1"
    if constraint == "D5":
        # Apply the same center-interval and endpoint test to the start value.
        r = format(float(spec.range_threshold) * (1000 if spec.name == "telecom" else 1), '.15g')
        gap = format(float(spec.end_gap) * (1000 if spec.name == "telecom" else 1), '.15g')
        d = "(s.x-s.y)"
        lo = f"GREATEST(1, {d}-{r})"
        hi = f"LEAST({r}, {d}+{r})"
        condition = f"{lo} <= {hi} AND ({lo} <= LEAST({hi}, {d}-{gap}) OR GREATEST({lo}, {d}+{gap}) <= {hi})"
    else:
        condition = "TRUE"
    return ("GRAPH cpq_graph\nMATCH ANY (s WHERE "
            f"s.qm_id = @start_id AND s.label = {label} AND {condition}"
            f")\nRETURN 1 AS hit\nLIMIT 1")


def unbounded_spanner(spec, constraint, template, *, start_id=None, profile="complex", register_semantics="source", max_hops=100):
    family(constraint)  # also rejects the removed legacy D13 explicitly
    if profile not in ("simple", "complex") or register_semantics not in ("source", "intended"):
        raise ValueError("Invalid profile or register semantics")
    if not isinstance(max_hops, int) or isinstance(max_hops, bool) or max_hops < 1 or max_hops > 100:
        raise ValueError("max_hops must be an integer in 1..100")
    where = _regex_condition(spec, template) + " AND " + _transition_labels(spec) + " AND " + _constraint(spec, constraint, template=template, profile=profile, register_semantics=register_semantics)
    if start_id is not None:
        where = where.replace("@start_id", literal(str(start_id)))
    queries = [
        "GRAPH cpq_graph\nMATCH ANY ((s)((u)-[e]->(v)){1," + str(max_hops) + "}(t) WHERE "
        + where + ")\nRETURN 1 AS hit\nLIMIT 1"
    ]
    if template in (2, 5, 7, 11) and constraint not in ("D4", "D6"):
        zero_q = _zero_hop(spec, constraint)
        if start_id is not None:
            zero_q = zero_q.replace("@start_id", literal(str(start_id)))
        queries.append(zero_q)
    return queries

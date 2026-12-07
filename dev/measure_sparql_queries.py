"""SPARQL query optimisation experiment on one stored snapshot (before / after / rejected).

Read-only: loads the latest READY snapshot's stored N-Triples from
`service_snapshots` plus the T-Box from PRIVATE_INPUT_ROOT, runs every query
variant on the same in-memory graph, checks each one returns exactly the rows
of the query as it was before the optimisation, and prints timings and row
counts only (no entity ids, values or schema text).

  BEFORE    query texts as merged in DEC-H76 (kept here so the comparison can be rerun;
            class_path gets the same `?ancestor` tie-break so row order is comparable)
  AFTER     the texts now in service.sparql_checks, run through its prepared-query cache
  REJECTED  rewrites tried and dropped (slower, or a different answer)

Usage:
  PRIVATE_INPUT_ROOT=... .venv/bin/python dev/measure_sparql_queries.py --runtime-file <runtime.json> \
      --postgres-port P --neo4j-http-port H --neo4j-bolt-port B [--schema-slot ontology-v1.4] [--reps 15] [--entities 30]
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import random
import statistics
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import psycopg  # noqa: E402
from psycopg.rows import dict_row  # noqa: E402
from rdflib import Literal  # noqa: E402

from dev.service_stack import load_runtime, runtime_path  # noqa: E402
from service.ontology import OntologyCatalog  # noqa: E402
from service.projections import OntologyProjector  # noqa: E402
from service import sparql_checks as sc  # noqa: E402

BEFORE_RECONCILE = {
    "entity_ids": "SELECT ?entity ?id WHERE { ?entity proj:sourceEntityId ?id }",
    "entity_classes": "SELECT ?class (COUNT(?entity) AS ?n) WHERE { ?entity proj:sourceEntityId ?id ; a ?class } GROUP BY ?class",
    "untyped_entities": "SELECT (COUNT(?entity) AS ?n) WHERE { ?entity proj:sourceEntityId ?id FILTER NOT EXISTS { ?entity a ?class } }",
    "statements": "SELECT (COUNT(?statement) AS ?n) WHERE { ?statement a rdf:Statement }",
    "statement_predicates": "SELECT ?predicate (COUNT(?statement) AS ?n) WHERE { ?statement a rdf:Statement ; rdf:predicate ?predicate } GROUP BY ?predicate",
    "unmapped_statements": "SELECT (COUNT(?statement) AS ?n) WHERE { ?statement a rdf:Statement FILTER NOT EXISTS { ?statement rdf:predicate ?p } }",
    "dangling_statements": ("SELECT (COUNT(?statement) AS ?n) WHERE { ?statement a rdf:Statement ; rdf:subject ?s ; rdf:object ?o "
                            "FILTER (NOT EXISTS { ?s proj:sourceEntityId ?a } || NOT EXISTS { ?o proj:sourceEntityId ?b }) }"),
    "unasserted_statements": ("SELECT (COUNT(?statement) AS ?n) WHERE { ?statement a rdf:Statement ; rdf:subject ?s ; rdf:predicate ?p ; rdf:object ?o "
                              "FILTER NOT EXISTS { ?s ?p ?o } }"),
}
BEFORE_NAMED = {
    "neighbors": """SELECT ?direction ?predicate ?other WHERE {
  ?focus proj:sourceEntityId ?id .
  { ?focus ?predicate ?other . BIND("out" AS ?direction) }
  UNION
  { ?other ?predicate ?focus . BIND("in" AS ?direction) }
  ?other proj:sourceEntityId ?otherId .
} ORDER BY ?direction ?predicate ?otherId""",
    "class_path": """SELECT ?ancestor (COUNT(DISTINCT ?mid) AS ?step) WHERE {
  ?focus proj:sourceEntityId ?id ; a ?class .
  ?class rdfs:subClassOf* ?mid .
  ?mid rdfs:subClassOf* ?ancestor .
  FILTER (isIRI(?mid) && isIRI(?ancestor))
} GROUP BY ?ancestor ORDER BY ?step ?ancestor""",
}

REJECTED = {
    "dangling_statements": {
        "UNION of two NOT EXISTS": """SELECT (COUNT(DISTINCT ?statement) AS ?n) WHERE {
  { ?statement a rdf:Statement ; rdf:subject ?s ; rdf:object ?o FILTER NOT EXISTS { ?s proj:sourceEntityId ?a } }
  UNION
  { ?statement a rdf:Statement ; rdf:subject ?s ; rdf:object ?o FILTER NOT EXISTS { ?o proj:sourceEntityId ?b } } }""",
        "MINUS on both ends": """SELECT (COUNT(?statement) AS ?n) WHERE {
  ?statement a rdf:Statement ; rdf:subject ?s ; rdf:object ?o
  MINUS { ?statement rdf:subject ?s1 ; rdf:object ?o1 . ?s1 proj:sourceEntityId ?a . ?o1 proj:sourceEntityId ?b } }""",
        "all minus matched (OPTIONAL+BIND)": """SELECT ((COUNT(DISTINCT ?statement) - COUNT(DISTINCT ?ok)) AS ?n) WHERE {
  ?statement a rdf:Statement ; rdf:subject ?s ; rdf:object ?o
  OPTIONAL { ?s proj:sourceEntityId ?a . ?o proj:sourceEntityId ?b BIND(?statement AS ?ok) } }""",
    },
    "unasserted_statements": {
        "MINUS { ?s ?p ?o }": """SELECT (COUNT(?statement) AS ?n) WHERE {
  ?statement a rdf:Statement ; rdf:subject ?s ; rdf:predicate ?p ; rdf:object ?o
  MINUS { ?s ?p ?o } }""",
        "all minus matched (OPTIONAL+BIND)": """SELECT ((COUNT(DISTINCT ?statement) - COUNT(DISTINCT ?ok)) AS ?n) WHERE {
  ?statement a rdf:Statement ; rdf:subject ?s ; rdf:predicate ?p ; rdf:object ?o
  OPTIONAL { ?s ?p ?o BIND(?statement AS ?ok) } }""",
    },
    "entity_classes": {
        "type pattern first": "SELECT ?class (COUNT(?entity) AS ?n) WHERE { ?entity a ?class ; proj:sourceEntityId ?id } GROUP BY ?class",
    },
    "class_path": {
        "ancestors first, then middles": """SELECT ?ancestor (COUNT(DISTINCT ?mid) AS ?step) WHERE {
  ?focus proj:sourceEntityId ?id ; a ?class .
  ?class rdfs:subClassOf* ?ancestor . ?class rdfs:subClassOf* ?mid . ?mid rdfs:subClassOf* ?ancestor .
  FILTER (isIRI(?mid) && isIRI(?ancestor))
} GROUP BY ?ancestor ORDER BY ?step ?ancestor""",
        "class from a subquery": """SELECT ?ancestor (COUNT(DISTINCT ?mid) AS ?step) WHERE {
  { SELECT DISTINCT ?class WHERE { ?focus proj:sourceEntityId ?id ; a ?class } }
  ?class rdfs:subClassOf* ?mid . ?mid rdfs:subClassOf* ?ancestor .
  FILTER (isIRI(?mid) && isIRI(?ancestor))
} GROUP BY ?ancestor ORDER BY ?step ?ancestor""",
    },
}

ORDERED = {"neighbors", "class_path", "approval_gaps"}


def rows_of(result, ordered):
    rows = [tuple("" if value is None else str(value) for value in row) for row in result]
    return rows if ordered else sorted(rows)


def median_ms(fn, reps, warm=3):
    for _ in range(warm):
        fn()
    samples = []
    for _ in range(reps):
        started = time.perf_counter()
        fn()
        samples.append((time.perf_counter() - started) * 1000)
    return statistics.median(samples)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--runtime-file", required=True)
    parser.add_argument("--postgres-port", type=int, required=True)
    parser.add_argument("--neo4j-http-port", type=int, default=0)
    parser.add_argument("--neo4j-bolt-port", type=int, default=0)
    parser.add_argument("--schema-slot", default="full-delivery-v1.3")
    parser.add_argument("--reps", type=int, default=15)
    parser.add_argument("--entities", type=int, default=30)
    parser.add_argument("--seed", type=int, default=7)
    args = parser.parse_args()
    root = os.environ.get("PRIVATE_INPUT_ROOT")
    if not root:
        sys.exit("PRIVATE_INPUT_ROOT required")
    settings = load_runtime(runtime_path(args.runtime_file), (args.postgres_port, args.neo4j_http_port, args.neo4j_bolt_port))
    catalog = OntologyCatalog.from_private_root(Path(root), source_version=args.schema_slot)
    projector = OntologyProjector(catalog, None)
    with psycopg.connect(settings["DATABASE_URL"], row_factory=dict_row) as conn:
        conn.read_only = True
        row = conn.execute("SELECT ledger_version, payload, rdf_turtle FROM service_snapshots WHERE company_id='DEMO-A' AND run_id='INITIAL' "
                           "AND projection->>'state'='READY' AND rdf_turtle IS NOT NULL ORDER BY ledger_version DESC LIMIT 1").fetchone()
    loaded = sc.SnapshotSparql(row["rdf_turtle"], projector.tbox)
    graph, prefix = loaded.graph, loaded.prefix
    sample = random.Random(args.seed).sample(sorted(loaded.ids), min(args.entities, len(loaded.ids)))
    print(f"snapshot v{row['ledger_version']}: {loaded.data_triple_count} data triples, {len(graph)} with T-Box, "
          f"{len(loaded.ids)} entities, entity sample {len(sample)}, reps {args.reps}")

    def text_run(text, key):  # parse + translate on every call, as before
        if key in sc.NAMED_QUERIES and sc.NAMED_QUERIES[key]["needs_entity"]:
            return lambda: [rows_of(graph.query(prefix + text, initBindings={"id": Literal(e)}), key in ORDERED) for e in sample]
        return lambda: rows_of(graph.query(prefix + text), key in ORDERED)

    def after_run(key):  # the shipped code path (prepared-query cache)
        if key in sc.NAMED_QUERIES:
            if sc.NAMED_QUERIES[key]["needs_entity"]:
                return lambda: [rows_of(graph.query(sc._prepared(prefix + sc.NAMED_QUERIES[key]["text"]), initBindings={"id": Literal(e)}), key in ORDERED)
                                for e in sample]
            return lambda: rows_of(graph.query(sc._prepared(prefix + sc.NAMED_QUERIES[key]["text"])), key in ORDERED)
        return lambda: rows_of(graph.query(sc._prepared(prefix + sc.RECONCILE_QUERIES[key])), False)

    # 1. Named queries: before (text each call) vs after (rewrite + prepared).
    print("\nnamed queries (median ms; entity queries = whole sample)")
    print(f"{'query':<16}{'before':>9}{'after':>9}{'speed-up':>10}  same rows")
    total_before = total_after = 0.0
    for key in sc.NAMED_QUERIES:
        if not loaded.available[key]:
            continue
        before_fn = text_run(BEFORE_NAMED.get(key, sc.NAMED_QUERIES[key]["text"]), key)
        after_fn = after_run(key)
        same = before_fn() == after_fn()
        b, a = median_ms(before_fn, args.reps), median_ms(after_fn, args.reps)
        total_before += b
        total_after += a
        print(f"{key:<16}{b:>9.1f}{a:>9.1f}{b / a:>9.2f}x  {'yes' if same else 'NO'}")
    print(f"{'all':<16}{total_before:>9.1f}{total_after:>9.1f}{total_before / total_after:>9.2f}x")

    # 2. Reconciliation counts: before (8 queries, text each call) vs after (6 queries, prepared).
    def before_counts():
        def q(key):
            return list(graph.query(prefix + BEFORE_RECONCILE[key]))
        classes = {str(r[0]): int(r[1]) for r in q("entity_classes")}
        if (n := int(q("untyped_entities")[0][0])):
            classes[None] = n
        predicates = {str(r[0]): int(r[1]) for r in q("statement_predicates")}
        if (n := int(q("unmapped_statements")[0][0])):
            predicates[None] = n
        return (len(q("entity_ids")), classes, predicates, *(int(q(k)[0][0]) for k in ("statements", "dangling_statements", "unasserted_statements")))

    def after_counts():
        def q(key):
            return list(graph.query(sc._prepared(prefix + sc.RECONCILE_QUERIES[key])))
        classes = {(None if r[0] is None else str(r[0])): int(r[1]) for r in q("entity_classes")}
        predicates = {(None if r[0] is None else str(r[0])): int(r[1]) for r in q("statement_predicates")}
        return (len(q("entity_ids")), classes, predicates, *(int(q(k)[0][0]) for k in ("statements", "dangling_statements", "unasserted_statements")))
    same = before_counts() == after_counts()
    b, a = median_ms(before_counts, args.reps), median_ms(after_counts, args.reps)
    print(f"\nreconciliation counts: {len(BEFORE_RECONCILE)} queries {b:.1f} ms -> {len(sc.RECONCILE_QUERIES)} queries {a:.1f} ms "
          f"({b / a:.2f}x) same counts {'yes' if same else 'NO'}")

    # 3. Rejected rewrites, each against the shipped query.
    print("\nrejected rewrites (median ms; vs shipped)")
    for key, variants in REJECTED.items():
        shipped_fn = after_run(key)
        shipped_rows = shipped_fn()
        shipped_ms = median_ms(shipped_fn, args.reps)
        print(f"  {key:<24}{'shipped':<36}{shipped_ms:>9.1f}")
        for name, text in variants.items():
            fn = text_run(text, key)
            same = fn() == shipped_rows
            ms = median_ms(fn, args.reps)
            print(f"  {'':<24}{name:<36}{ms:>9.1f}{shipped_ms / ms:>8.2f}x  same rows {'yes' if same else 'NO'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

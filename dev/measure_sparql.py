"""Measure the SPARQL reconciliation on stored ledger snapshots.

Read-only: reads `service_snapshots` (payload, projection, stored N-Triples) and
the Neo4j projection, injects faults into in-memory copies, and prints
aggregated counts and timings only (no entity ids, values or schema text). The
schema comes from PRIVATE_INPUT_ROOT.

Compared checks
  T  totals only: entity count and relationship count agree across the ledger,
     RDF and Neo4j (what a plain count comparison would see)
  S  full SPARQL reconciliation (ids, per-class and per-predicate counts,
     statements without ends or without their triple)

Faults (each in its own copy of the latest snapshot)
  R1 one asserted relationship triple dropped, its reified statement kept
     (once per predicate in use)
  R2 one entity's triples dropped from the RDF (seeded sample)
  R3 one entity's class changed to another class in use (seeded sample)
  R4 one relationship's target changed to another entity, statement kept (seeded sample)
  R5 one relationship missing from the Neo4j side (seeded sample)

Usage:
  PRIVATE_INPUT_ROOT=... .venv/bin/python dev/measure_sparql.py --runtime-file <runtime.json> \
      --postgres-port P --neo4j-http-port H --neo4j-bolt-port B [--schema-slot ontology-v1.4] [--samples 40]
"""

from __future__ import annotations

import argparse
from copy import deepcopy
import os
from pathlib import Path
import random
import statistics
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import psycopg  # noqa: E402
from psycopg.rows import dict_row  # noqa: E402
from neo4j import GraphDatabase  # noqa: E402

from dev.service_stack import load_runtime, runtime_path  # noqa: E402
from service.ontology import OntologyCatalog  # noqa: E402
from service.projections import OntologyProjector  # noqa: E402
from service.sparql_checks import SnapshotSparql  # noqa: E402

RDF_TYPE = "<http://www.w3.org/1999/02/22-rdf-syntax-ns#type>"
SOURCE_ID = "<urn:ontologics:projection:sourceEntityId>"


def split(line: str) -> tuple[str, str, str]:
    subject, predicate, rest = line.split(" ", 2)
    return subject, predicate, rest[:-2].rstrip() if rest.endswith(" .") else rest


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--runtime-file", required=True)
    parser.add_argument("--postgres-port", type=int, required=True)
    parser.add_argument("--neo4j-http-port", type=int, required=True)
    parser.add_argument("--neo4j-bolt-port", type=int, required=True)
    parser.add_argument("--schema-slot", default="full-delivery-v1.3")
    parser.add_argument("--samples", type=int, default=40)
    parser.add_argument("--seed", type=int, default=7)
    args = parser.parse_args()
    root = os.environ.get("PRIVATE_INPUT_ROOT")
    if not root:
        sys.exit("PRIVATE_INPUT_ROOT required")
    settings = load_runtime(runtime_path(args.runtime_file), (args.postgres_port, args.neo4j_http_port, args.neo4j_bolt_port))
    catalog = OntologyCatalog.from_private_root(Path(root), source_version=args.schema_slot)
    driver = GraphDatabase.driver(settings.get("NEO4J_URI", f"bolt://127.0.0.1:{args.neo4j_bolt_port}"),
                                  auth=("neo4j", settings["NEO4J_PASSWORD"]), connection_timeout=5)
    projector = OntologyProjector(catalog, driver)
    with psycopg.connect(settings["DATABASE_URL"], row_factory=dict_row) as conn:
        conn.read_only = True
        rows = conn.execute("SELECT ledger_version, payload, projection, rdf_turtle FROM service_snapshots "
                            "WHERE company_id='DEMO-A' AND run_id='INITIAL' ORDER BY ledger_version").fetchall()


    def neo_read(projection):
        try:
            return projector.read_projection(projection), None
        except Exception as error:  # report the code only
            return None, (error.args[0] if error.args else "NEO4J_READ_FAILED")

    def run(rdf_text, payload, neo, neo_error):
        loaded = SnapshotSparql(rdf_text, projector.tbox)
        report = loaded.reconcile(payload, neo, neo_error, projector.resolve_class, projector.resolve_predicate)
        return loaded, report

    def totals_flag(report):
        checks = {check["key"]: check for check in report["checks"]}
        return not (checks["entity_count"]["ok"] and checks["relationship_count"]["ok"])

    # Clean versions
    states, load_ms, check_ms = {}, [], []
    for row in rows:
        projection = row["projection"] or {}
        if projection.get("state") != "READY" or not row["rdf_turtle"]:
            states["NOT_READY"] = states.get("NOT_READY", 0) + 1
            continue
        neo, neo_error = neo_read(projection)
        started = time.perf_counter()
        loaded, report = run(row["rdf_turtle"], row["payload"], neo, neo_error)
        check_ms.append(report["elapsed_ms"]); load_ms.append(loaded.load_ms)
        label = report["state"] if report["state"] != "PARTIAL" else f"PARTIAL({report['neo4j']['code']})"
        states[label] = states.get(label, 0) + 1
    print(f"clean versions: {len(rows)}  states: {states}")
    print(f"  RDF load ms median {statistics.median(load_ms):.0f} max {max(load_ms)}; reconcile ms median {statistics.median(check_ms):.0f} max {max(check_ms)}")

    latest = rows[-1]
    payload = latest["payload"]
    neo_clean, neo_error = neo_read(latest["projection"])
    if neo_clean is None:
        print(f"latest Neo4j unreadable ({neo_error}); fault runs need it")
        return 1
    lines = latest["rdf_turtle"].splitlines()
    entity_of = {}
    for line in lines:
        subject, predicate, _ = split(line)
        if predicate == SOURCE_ID:
            entity_of[subject] = True
    entities = list(entity_of)
    type_lines = [i for i, line in enumerate(lines) if split(line)[1] == RDF_TYPE and split(line)[0] in entity_of]
    classes_in_use = sorted({split(lines[i])[2] for i in type_lines})
    asserted = [i for i, line in enumerate(lines) if split(line)[0] in entity_of and split(line)[2] in entity_of]
    by_predicate = {}
    for i in asserted:
        by_predicate.setdefault(split(lines[i])[1], i)
    rng = random.Random(args.seed)

    results = {}

    def record(kind, rdf_lines, neo):
        _, report = run("\n".join(rdf_lines) + "\n", payload, neo, None)
        tally = results.setdefault(kind, {"cases": 0, "T": 0, "S": 0})
        tally["cases"] += 1
        tally["T"] += totals_flag(report)
        tally["S"] += report["state"] == "MISMATCH"

    for i in by_predicate.values():  # R1
        record("R1 triple dropped, statement kept", [line for j, line in enumerate(lines) if j != i], neo_clean)
    for subject in rng.sample(entities, min(args.samples, len(entities))):  # R2
        record("R2 entity missing from RDF", [line for line in lines if not line.startswith(subject + " ")], neo_clean)
    for i in rng.sample(type_lines, min(args.samples, len(type_lines))):  # R3
        subject, predicate, current = split(lines[i])
        other = rng.choice([cls for cls in classes_in_use if cls != current])
        changed = list(lines); changed[i] = f"{subject} {predicate} {other} ."
        record("R3 entity class changed", changed, neo_clean)
    for i in rng.sample(asserted, min(args.samples, len(asserted))):  # R4
        subject, predicate, target = split(lines[i])
        other = rng.choice([entity for entity in entities if entity not in (subject, target)])
        changed = list(lines); changed[i] = f"{subject} {predicate} {other} ."
        record("R4 relationship target changed", changed, neo_clean)
    for index in rng.sample(range(len(neo_clean["edges"])), min(args.samples, len(neo_clean["edges"]))):  # R5
        neo = deepcopy(neo_clean); del neo["edges"][index]
        record("R5 relationship missing in Neo4j", lines, neo)

    total = {"cases": 0, "T": 0, "S": 0}
    print("fault                                 cases   T totals only   S SPARQL reconcile")
    for kind, tally in results.items():
        for key in total:
            total[key] += tally[key]
        print(f"{kind:<38}{tally['cases']:>5}   {tally['T']:>4} ({tally['T'] / tally['cases']:.1%})   {tally['S']:>4} ({tally['S'] / tally['cases']:.1%})")
    print(f"{'total':<38}{total['cases']:>5}   {total['T']:>4} ({total['T'] / total['cases']:.1%})   {total['S']:>4} ({total['S'] / total['cases']:.1%})")
    driver.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

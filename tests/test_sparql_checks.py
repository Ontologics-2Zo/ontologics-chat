"""SPARQL reconciliation and fixed queries on a synthetic schema and snapshot (no private data)."""

from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import tempfile
import unittest

from service.ontology import OntologyCatalog, SchemaInput
from service.projections import OntologyProjector
from service.sparql_checks import NAMED_QUERIES, SnapshotSparql, SparqlError

TBOX = b'''@prefix ex: <urn:test:> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
ex:Entity a owl:Class .
ex:Record a owl:Class ; rdfs:subClassOf ex:Entity .
ex:BOMSnapshot a owl:Class ; rdfs:subClassOf ex:Entity .
ex:BOMLine a owl:Class ; rdfs:subClassOf ex:Record .
ex:SourceRow a owl:Class ; rdfs:subClassOf ex:Record .
ex:BOMApplication a owl:Class ; rdfs:subClassOf ex:Record .
ex:DocumentVersion a owl:Class ; rdfs:subClassOf ex:Entity .
ex:ApprovalGrant a owl:Class ; rdfs:subClassOf ex:Record .
ex:hasBOMLine a owl:ObjectProperty .
ex:lineSourceRow a owl:ObjectProperty .
ex:lineHasApplication a owl:ObjectProperty .
ex:approvalForDocumentVersion a owl:ObjectProperty .
'''
SHAPES = b'''@prefix ex: <urn:test:> .
@prefix sh: <http://www.w3.org/ns/shacl#> .
ex:Shape a sh:NodeShape ; sh:targetClass ex:BOMSnapshot .
'''
ADAPTERS = {"predicate_aliases": {}, "type_aliases": {}, "direction": "preserve"}


def entity(entity_id, kind):
    return {"id": entity_id, "type": kind, "attributes": {"secret_note": "ATTRIBUTE_SENTINEL"}, "evidence": {"text": "EVIDENCE_SENTINEL"}}


def edge(edge_id, source, predicate, target):
    return {"id": edge_id, "source": source, "predicate": predicate, "target": target, "evidence": {}}


def payload():
    entities = [entity("bom", "BOMSnapshot"), entity("v1", "DocumentVersion"), entity("v2", "DocumentVersion"),
                entity("grant", "ApprovalGrant"), entity("app", "BOMApplication")]
    relationships = []
    for index in (1, 2, 3):
        entities += [entity(f"line{index}", "BOMLine"), entity(f"row{index}", "SourceRow")]
        relationships += [edge(f"e-line{index}", "bom", "hasBOMLine", f"line{index}"),
                          edge(f"e-row{index}", f"line{index}", "lineSourceRow", f"row{index}")]
    relationships += [edge("e-app", "line1", "lineHasApplication", "app"),
                      edge("e-grant", "grant", "approvalForDocumentVersion", "v1")]
    return {"metadata": {"company_id": "DEMO-T", "run_id": "INITIAL"}, "entities": entities, "relationships": relationships}


class SparqlCheckTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        root = Path(cls.temp.name)
        rows = []
        for name, content in (("tbox.ttl", TBOX), ("shapes.ttl", SHAPES), ("predicate_adapters.json", json.dumps(ADAPTERS).encode())):
            (root / name).write_bytes(content)
            rows.append({"path": name, "slot": "synthetic", "bytes": len(content), "sha256": sha256(content).hexdigest()})
        (root / "SOURCE_MANIFEST.json").write_text(json.dumps({"files": rows}))
        specs = [SchemaInput(name, role, "synthetic-v1") for name, role in (
            ("tbox.ttl", "tbox"), ("shapes.ttl", "shapes"), ("predicate_adapters.json", "adapters"))]
        cls.projector = OntologyProjector(OntologyCatalog.load(root, specs))

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def project(self, data=None):
        data = data or payload()
        projection = self.projector.project(data, 3, "DEMO-T", "INITIAL")
        return data, projection

    def sparql(self, rdf):
        return SnapshotSparql(rdf, self.projector.tbox)

    def reconcile(self, sparql, data, neo):
        return sparql.reconcile(data, neo, None if neo else "NEO4J_NOT_CONFIGURED", self.projector.resolve_class, self.projector.resolve_predicate)

    def test_matching_ledger_rdf_and_neo4j(self):
        data, projection = self.project()
        report = self.reconcile(self.sparql(projection["rdf_turtle"]), data, deepcopy(projection["graph"]))
        self.assertEqual((report["state"], report["mismatch_count"]), ("MATCH", 0), report)
        checks = {check["key"]: check for check in report["checks"]}
        self.assertEqual((checks["entity_count"]["ledger"], checks["entity_count"]["rdf"], checks["entity_count"]["neo4j"]), (11, 11, 11))
        self.assertEqual((checks["relationship_count"]["rdf"], checks["dangling_statements"]["rdf"]), (8, 0))
        self.assertEqual(checks["class_counts"]["groups"], 6)

    def test_without_neo4j_is_partial_not_match(self):
        data, projection = self.project()
        report = self.reconcile(self.sparql(projection["rdf_turtle"]), data, None)
        self.assertEqual(report["state"], "PARTIAL")
        self.assertEqual(report["neo4j"], {"state": "ERROR", "code": "NEO4J_NOT_CONFIGURED"})

    def test_missing_triple_entity_and_neo4j_edge_are_reported(self):
        data, projection = self.project()
        lines = projection["rdf_turtle"].splitlines()
        line_uri = next(line.split()[0] for line in lines if "sourceEntityId" in line and '"line3"' in line)
        row_uri = next(line.split()[0] for line in lines if "sourceEntityId" in line and '"row3"' in line)
        # Drop the asserted line3 -> row3 triple but keep its reified statement, and drop row3 entirely.
        broken = [line for line in lines if not (line.startswith(line_uri) and "lineSourceRow" in line) and not line.startswith(row_uri)]
        neo = deepcopy(projection["graph"])
        neo["edges"] = [item for item in neo["edges"] if item["id"] != "e-app"]
        report = self.reconcile(self.sparql("\n".join(broken) + "\n"), data, neo)
        checks = {check["key"]: check for check in report["checks"]}
        self.assertEqual(report["state"], "MISMATCH")
        self.assertEqual(checks["entity_ids"]["rdf"]["missing"], ["row3"])
        self.assertEqual(checks["dangling_statements"]["rdf"], 1)
        self.assertEqual(checks["unasserted_statements"]["rdf"], 1)
        self.assertIn({"term": "SourceRow", "ledger": 3, "rdf": 2, "neo4j": 3}, checks["class_counts"]["mismatches"])
        self.assertIn({"term": "lineHasApplication", "ledger": 1, "rdf": 1, "neo4j": 0}, checks["predicate_counts"]["mismatches"])

    def test_untyped_entity_and_statement_without_predicate_are_counted_as_unmapped(self):
        data, projection = self.project()
        lines = projection["rdf_turtle"].splitlines()
        row_uri = next(line.split()[0] for line in lines if "sourceEntityId" in line and '"row2"' in line)
        statement = next(line.split()[0] for line in lines if line.split()[1].endswith("#predicate>") and "lineHasApplication" in line)
        broken = [line for line in lines if not (line.startswith(row_uri) and "#type>" in line.split()[1])
                  and not (line.startswith(statement + " ") and line.split()[1].endswith("#predicate>"))]
        report = self.reconcile(self.sparql("\n".join(broken) + "\n"), data, deepcopy(projection["graph"]))
        checks = {check["key"]: check for check in report["checks"]}
        self.assertIn({"term": "(미매핑)", "ledger": 0, "rdf": 1, "neo4j": 0}, checks["class_counts"]["mismatches"])
        self.assertIn({"term": "SourceRow", "ledger": 3, "rdf": 2, "neo4j": 3}, checks["class_counts"]["mismatches"])
        self.assertIn({"term": "(미매핑)", "ledger": 0, "rdf": 1, "neo4j": 0}, checks["predicate_counts"]["mismatches"])
        self.assertEqual(checks["relationship_count"]["rdf"], 8)

    def test_named_queries_return_ids_terms_and_counts_only(self):
        data, projection = self.project()
        sparql = self.sparql(projection["rdf_turtle"])
        self.assertTrue(all(item["available"] for item in sparql.catalog() if item["name"] in ("bom_trace", "approval_gaps")))
        bom = sparql.run_named("bom_trace")
        self.assertEqual(bom["columns"], ["bom", "lines", "sourceRows", "appliedLines"])
        self.assertEqual(bom["rows"], [[{"entity": "bom"}, 3, 3, 1]])
        self.assertEqual(sparql.run_named("approval_gaps")["rows"], [[{"entity": "v2"}]])
        neighbors = sparql.run_named("neighbors", "line1")
        self.assertEqual(neighbors["rows"], [["in", {"term": "hasBOMLine"}, {"entity": "bom"}],
                                             ["out", {"term": "lineHasApplication"}, {"entity": "app"}],
                                             ["out", {"term": "lineSourceRow"}, {"entity": "row1"}]])
        path = sparql.run_named("class_path", "line1")
        self.assertEqual(path["rows"], [[{"term": "BOMLine"}, 1], [{"term": "Record"}, 2], [{"term": "Entity"}, 3]])
        text = json.dumps([bom, neighbors, path, sparql.catalog()], ensure_ascii=False)
        self.assertNotIn("ATTRIBUTE_SENTINEL", text)
        self.assertNotIn("EVIDENCE_SENTINEL", text)

    def test_query_without_its_terms_is_unavailable(self):
        data, projection = self.project()
        sparql = self.sparql(projection["rdf_turtle"])
        self.assertFalse(sparql.available["lot_trace"])  # the synthetic T-Box has no LOT terms
        with self.assertRaises(SparqlError) as error:
            sparql.run_named("lot_trace")
        self.assertEqual(error.exception.code, "SPARQL_QUERY_UNAVAILABLE")

    def test_entity_is_bound_not_injected(self):
        data, projection = self.project()
        sparql = self.sparql(projection["rdf_turtle"])
        for value in ('line1" } UNION { ?a ?b ?c', None, "", "nope"):
            with self.subTest(value=value), self.assertRaises(SparqlError) as error:
                sparql.run_named("neighbors", value)
            self.assertEqual(error.exception.code, "ENTITY_NOT_IN_SNAPSHOT")
        with self.assertRaises(SparqlError) as error:
            sparql.run_named("SELECT * WHERE { ?s ?p ?o }")
        self.assertEqual(error.exception.code, "UNKNOWN_SPARQL_QUERY")

    def test_unreadable_rdf_is_an_error(self):
        with self.assertRaises(SparqlError) as error:
            self.sparql("this is not n-triples")
        self.assertEqual(error.exception.code, "STORED_RDF_UNREADABLE")

    def test_catalog_queries_are_select_only(self):
        for name, spec in NAMED_QUERIES.items():
            with self.subTest(name=name):
                self.assertTrue(spec["text"].lstrip().upper().startswith("SELECT"))
                for word in ("INSERT", "DELETE", "LOAD", "CLEAR", "SERVICE"):
                    self.assertNotIn(word, spec["text"].upper().split())


if __name__ == "__main__":
    unittest.main()

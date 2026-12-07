"""SPARQL over the stored RDF projection of one ledger snapshot.

Two read-only uses, both on the N-Triples saved with a READY projection:

- reconcile(): counts the projected RDF with SPARQL and compares it with the
  PostgreSQL ledger payload and the Neo4j projection of the same version
  (entity ids, entities per class, relationships per predicate, and
  relationship statements whose ends or triple are missing).
- run_named(): runs one query from a fixed catalog. Callers pick a query by
  name and may pass one entity id, which is bound with initBindings and never
  pasted into query text. There is no free-text SPARQL.

Results carry entity ids, schema term names and counts only, never attribute
values or evidence text. Nothing here writes to the ledger, changes the
projection READY rule, or feeds answer quantities.
"""

from __future__ import annotations

from collections import Counter
from functools import lru_cache
from time import perf_counter
from typing import Any, Callable

from rdflib import OWL, RDF, RDFS, Graph, Literal, URIRef
from rdflib.plugins.sparql import prepareQuery
from rdflib.plugins.sparql.sparql import Query

PROJECTION_NS = "urn:ontologics:projection:"
ROW_LIMIT = 50
LIST_LIMIT = 20
UNMAPPED = "(미매핑)"


def _local(term: Any) -> str:
    return str(term).rsplit("#", 1)[-1].rsplit("/", 1)[-1].rsplit(":", 1)[-1]


def _prefixes(schema_ns: str | None) -> str:
    lines = [f"PREFIX proj: <{PROJECTION_NS}>", f"PREFIX rdf: <{RDF}>", f"PREFIX rdfs: <{RDFS}>", f"PREFIX owl: <{OWL}>"]
    if schema_ns:
        lines.insert(0, f"PREFIX onto: <{schema_ns}>")
    return "\n".join(lines) + "\n"


# Reconciliation queries. They count what the projection wrote; the ledger and
# Neo4j sides are counted separately in Python from their own data.
# Untyped entities and statements without a predicate come back as the unbound
# group of the OPTIONAL counts (one pass each instead of a grouped count plus a
# separate FILTER NOT EXISTS count; see SERVICE-SPARQL-OPTIMIZATION-20261207.md).
RECONCILE_QUERIES = {
    "entity_ids": "SELECT ?entity ?id WHERE { ?entity proj:sourceEntityId ?id }",
    "entity_classes": "SELECT ?class (COUNT(?entity) AS ?n) WHERE { ?entity proj:sourceEntityId ?id OPTIONAL { ?entity a ?class } } GROUP BY ?class",
    "statements": "SELECT (COUNT(?statement) AS ?n) WHERE { ?statement a rdf:Statement }",
    "statement_predicates": "SELECT ?predicate (COUNT(?statement) AS ?n) WHERE { ?statement a rdf:Statement OPTIONAL { ?statement rdf:predicate ?predicate } } GROUP BY ?predicate",
    "dangling_statements": ("SELECT (COUNT(?statement) AS ?n) WHERE { ?statement a rdf:Statement ; rdf:subject ?s ; rdf:object ?o "
                            "FILTER (NOT EXISTS { ?s proj:sourceEntityId ?a } || NOT EXISTS { ?o proj:sourceEntityId ?b }) }"),
    "unasserted_statements": ("SELECT (COUNT(?statement) AS ?n) WHERE { ?statement a rdf:Statement ; rdf:subject ?s ; rdf:predicate ?p ; rdf:object ?o "
                              "FILTER NOT EXISTS { ?s ?p ?o } }"),
}

# Fixed lookup catalog. `terms` are schema names the query needs; a query whose
# terms are not all in the loaded T-Box is reported unavailable, not run.
NAMED_QUERIES: dict[str, dict[str, Any]] = {
    "neighbors": {
        "label": "선택 객체의 직접 관계",
        "note": "선택한 객체에서 나가고 들어오는 관계를 술어와 함께 보여 줍니다.",
        "needs_entity": True, "terms": [],
        # The id lookup of the other end sits inside each branch so it joins the
        # few edges of the focus, not every projected entity.
        "text": """SELECT ?direction ?predicate ?other WHERE {
  ?focus proj:sourceEntityId ?id .
  { ?focus ?predicate ?other . ?other proj:sourceEntityId ?otherId . BIND("out" AS ?direction) }
  UNION
  { ?other ?predicate ?focus . ?other proj:sourceEntityId ?otherId . BIND("in" AS ?direction) }
} ORDER BY ?direction ?predicate ?otherId""",
    },
    "class_path": {
        "label": "선택 객체의 클래스 계층",
        "note": "선언 클래스에서 rdfs:subClassOf*로 올라간 상위 클래스입니다. 단계 1이 선언 클래스입니다.",
        "needs_entity": True, "terms": [],
        # The paths sit in a nested group: in one flat pattern rdflib orders the
        # unbound `?class rdfs:subClassOf* ?mid` first and walks every node.
        "text": """SELECT ?ancestor (COUNT(DISTINCT ?mid) AS ?step) WHERE {
  ?focus proj:sourceEntityId ?id ; a ?class .
  { ?class rdfs:subClassOf* ?mid . ?mid rdfs:subClassOf* ?ancestor }
  FILTER (isIRI(?mid) && isIRI(?ancestor))
} GROUP BY ?ancestor ORDER BY ?step ?ancestor""",
    },
    "bom_trace": {
        "label": "BOM 라인 → 원문 행 · 적용 연결",
        "note": "BOM 스냅숏마다 라인 수, 라인이 가리키는 원문 행 수, 적용 판단이 붙은 라인 수입니다.",
        "needs_entity": False, "terms": ["hasBOMLine", "lineSourceRow", "lineHasApplication"],
        "text": """SELECT ?bom (COUNT(DISTINCT ?line) AS ?lines) (COUNT(DISTINCT ?row) AS ?sourceRows) (COUNT(DISTINCT ?applied) AS ?appliedLines) WHERE {
  ?bom onto:hasBOMLine ?line .
  OPTIONAL { ?line onto:lineSourceRow ?row }
  OPTIONAL { ?line onto:lineHasApplication ?application . BIND(?line AS ?applied) }
} GROUP BY ?bom""",
    },
    "lot_trace": {
        "label": "LOT → 장착 보드 → 출하 · 도착",
        "note": "LOT마다 장착 기록으로 이어진 보드 수와, 그 보드 중 출하·도착 기록이 있는 수입니다.",
        "needs_entity": False, "terms": ["usesLot", "installedOn", "shipsBoard", "arrivedBoard"],
        "text": """SELECT ?lot (COUNT(DISTINCT ?board) AS ?installedBoards) (COUNT(DISTINCT ?shipped) AS ?shippedBoards) (COUNT(DISTINCT ?arrived) AS ?arrivedBoards) WHERE {
  ?installation onto:usesLot ?lot ; onto:installedOn ?board .
  OPTIONAL { ?shipment onto:shipsBoard ?board . BIND(?board AS ?shipped) }
  OPTIONAL { ?arrival onto:arrivedBoard ?board . BIND(?board AS ?arrived) }
} GROUP BY ?lot""",
    },
    "approval_gaps": {
        "label": "승인 기록이 없는 문서 버전",
        "note": "투영된 그래프 안에서 승인(ApprovalGrant)이 가리키지 않는 문서 버전입니다. 초안일 수 있으며 오류를 뜻하지는 않습니다.",
        "needs_entity": False, "terms": ["DocumentVersion", "approvalForDocumentVersion"],
        "text": """SELECT ?version WHERE {
  ?version a onto:DocumentVersion .
  FILTER NOT EXISTS { ?grant onto:approvalForDocumentVersion ?version }
} ORDER BY ?version""",
    },
}


@lru_cache(maxsize=64)
def _prepared(text: str) -> Query:
    """Parse and translate a catalog query once per prefix set; only fixed texts reach here."""
    return prepareQuery(text)


class SparqlError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class SnapshotSparql:
    """Stored RDF of one snapshot plus the T-Box, ready for SPARQL."""

    def __init__(self, rdf_text: str, tbox: Graph):
        started = perf_counter()
        graph = Graph()
        try:
            graph.parse(data=rdf_text, format="nt")
        except Exception:
            raise SparqlError("STORED_RDF_UNREADABLE") from None
        self.data_triple_count = len(graph)
        for triple in tbox:
            graph.add(triple)
        self.graph = graph
        self.schema_ns, self.available = self._catalog_terms(tbox)
        self.prefix = _prefixes(self.schema_ns)
        rows = graph.query(_prepared(self.prefix + RECONCILE_QUERIES["entity_ids"]))
        self.uri_to_id = {row.entity: str(row.id) for row in rows}
        self.ids = set(self.uri_to_id.values())
        self.load_ms = round((perf_counter() - started) * 1000)

    @staticmethod
    def _catalog_terms(tbox: Graph) -> tuple[str | None, dict[str, bool]]:
        defined = {term for term in tbox.subjects() if isinstance(term, URIRef)}
        by_local: dict[str, set] = {}
        for term in defined:
            by_local.setdefault(_local(term), set()).add(str(term))
        namespaces = set()
        for spec in NAMED_QUERIES.values():
            for name in spec["terms"]:
                for uri in by_local.get(name, ()):
                    namespaces.add(uri[: -len(name)])
        schema_ns = next(iter(namespaces)) if len(namespaces) == 1 else None
        available = {}
        for key, spec in NAMED_QUERIES.items():
            available[key] = all(schema_ns and (schema_ns + name) in by_local.get(name, ()) for name in spec["terms"])
        return schema_ns, available

    def _query(self, text: str, bindings: dict | None = None):
        try:
            return list(self.graph.query(_prepared(self.prefix + text), initBindings=bindings or {}))
        except Exception:
            raise SparqlError("SPARQL_EXECUTION_FAILED") from None

    def _count(self, name: str) -> int:
        return int(self._query(RECONCILE_QUERIES[name])[0][0])

    def _grouped(self, name: str) -> Counter:
        return Counter({UNMAPPED if row[0] is None else _local(row[0]): int(row[1]) for row in self._query(RECONCILE_QUERIES[name])})

    def catalog(self) -> list[dict]:
        return [{"name": key, "label": spec["label"], "note": spec["note"], "needs_entity": spec["needs_entity"],
                 "available": self.available[key], "sparql": self.prefix + spec["text"]} for key, spec in NAMED_QUERIES.items()]

    def _cell(self, value: Any) -> Any:
        if isinstance(value, URIRef):
            entity_id = self.uri_to_id.get(value)
            return {"entity": entity_id} if entity_id is not None else {"term": _local(value)}
        if isinstance(value, Literal):
            python = value.toPython()
            return python if isinstance(python, (int, str)) and not isinstance(python, bool) else str(value)
        return None

    def run_named(self, name: str, entity_id: str | None = None) -> dict[str, Any]:
        spec = NAMED_QUERIES.get(name)
        if spec is None:
            raise SparqlError("UNKNOWN_SPARQL_QUERY")
        if not self.available[name]:
            raise SparqlError("SPARQL_QUERY_UNAVAILABLE")
        bindings = None
        if spec["needs_entity"]:
            if not isinstance(entity_id, str) or entity_id not in self.ids:
                raise SparqlError("ENTITY_NOT_IN_SNAPSHOT")
            bindings = {"id": Literal(entity_id)}
        started = perf_counter()
        try:
            result = self.graph.query(_prepared(self.prefix + spec["text"]), initBindings=bindings or {})
            columns = [str(var) for var in result.vars]
            rows = []
            for index, row in enumerate(result):
                if index >= ROW_LIMIT:
                    break
                rows.append([self._cell(value) for value in row])
            total = len(result)
        except Exception:
            raise SparqlError("SPARQL_EXECUTION_FAILED") from None
        return {"name": name, "label": spec["label"], "note": spec["note"], "columns": columns, "rows": rows,
                "row_count": total, "truncated": total > len(rows), "entity_id": entity_id if spec["needs_entity"] else None,
                "elapsed_ms": round((perf_counter() - started) * 1000), "sparql": self.prefix + spec["text"]}

    def reconcile(self, payload: dict, neo4j_graph: dict | None, neo4j_error: str | None,
                  resolve_class: Callable[[str], Any], resolve_predicate: Callable[[str], Any]) -> dict[str, Any]:
        started = perf_counter()
        entities = payload.get("entities", [])
        relationships = payload.get("relationships", [])
        ledger_ids = {entity["id"] for entity in entities}
        ledger_classes = Counter(_local(term) if (term := resolve_class(entity.get("type", ""))) else UNMAPPED for entity in entities)
        ledger_predicates = Counter(_local(term) if (term := resolve_predicate(rel.get("predicate", ""))) else UNMAPPED for rel in relationships)

        rdf_classes = self._grouped("entity_classes")
        rdf_predicates = self._grouped("statement_predicates")
        statements = self._count("statements")
        dangling = self._count("dangling_statements")
        unasserted = self._count("unasserted_statements")

        neo = None
        if neo4j_graph is not None:
            nodes, edges = neo4j_graph.get("nodes", []), neo4j_graph.get("edges", [])
            neo = {"ids": {node["id"] for node in nodes},
                   "classes": Counter(_local(node["ontology_type"]) if node.get("ontology_type") else UNMAPPED for node in nodes),
                   "predicates": Counter(_local(edge["ontology_predicate"]) if edge.get("ontology_predicate") else UNMAPPED for edge in edges),
                   "edge_count": len(edges)}

        def grouped_check(key, label, ledger_side, rdf_side, neo_side):
            terms = sorted(set(ledger_side) | set(rdf_side) | set(neo_side or ()))
            mismatches = [{"term": term, "ledger": ledger_side.get(term, 0), "rdf": rdf_side.get(term, 0),
                           "neo4j": None if neo_side is None else neo_side.get(term, 0)} for term in terms
                          if ledger_side.get(term, 0) != rdf_side.get(term, 0) or (neo_side is not None and neo_side.get(term, 0) != ledger_side.get(term, 0))]
            return {"key": key, "label": label, "groups": len(terms), "mismatch_count": len(mismatches),
                    "mismatches": mismatches[:LIST_LIMIT], "ok": not mismatches}

        def ids_diff(other):
            return {"missing": sorted(ledger_ids - other)[:LIST_LIMIT], "extra": sorted(other - ledger_ids)[:LIST_LIMIT],
                    "missing_count": len(ledger_ids - other), "extra_count": len(other - ledger_ids)}

        rdf_ids = ids_diff(self.ids)
        neo_ids = ids_diff(neo["ids"]) if neo else None
        checks = [
            {"key": "entity_count", "label": "객체 수", "ledger": len(ledger_ids), "rdf": len(self.ids),
             "neo4j": len(neo["ids"]) if neo else None},
            {"key": "entity_ids", "label": "객체 ID 대조", "rdf": rdf_ids, "neo4j": neo_ids,
             "ok": not (rdf_ids["missing_count"] or rdf_ids["extra_count"]) and not (neo_ids and (neo_ids["missing_count"] or neo_ids["extra_count"]))},
            {"key": "relationship_count", "label": "관계 수", "ledger": len(relationships), "rdf": statements,
             "neo4j": neo["edge_count"] if neo else None},
            grouped_check("class_counts", "클래스별 객체 수", ledger_classes, rdf_classes, neo["classes"] if neo else None),
            grouped_check("predicate_counts", "술어별 관계 수", ledger_predicates, rdf_predicates, neo["predicates"] if neo else None),
            {"key": "dangling_statements", "label": "끝점이 없는 관계", "rdf": dangling, "expected": 0, "ok": dangling == 0},
            {"key": "unasserted_statements", "label": "근거 재현만 있고 트리플이 없는 관계", "rdf": unasserted, "expected": 0, "ok": unasserted == 0},
        ]
        for check in checks:
            if "ok" not in check:
                values = [check["ledger"], check["rdf"]] + ([check["neo4j"]] if check["neo4j"] is not None else [])
                check["ok"] = len(set(values)) == 1
        mismatch_count = sum(1 for check in checks if not check["ok"])
        state = "MISMATCH" if mismatch_count else ("MATCH" if neo else "PARTIAL")
        return {"state": state, "mismatch_count": mismatch_count, "checks": checks,
                "neo4j": {"state": "READ" if neo else "ERROR", "code": None if neo else (neo4j_error or "NEO4J_NOT_READ")},
                "rdf": {"source": "stored_projection", "data_triples": self.data_triple_count, "load_ms": self.load_ms},
                "query_count": len(RECONCILE_QUERIES), "queries": {key: self.prefix + text for key, text in RECONCILE_QUERIES.items()},
                "elapsed_ms": round((perf_counter() - started) * 1000), "engine": "rdflib-SPARQL-1.1"}

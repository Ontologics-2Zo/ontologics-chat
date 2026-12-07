import test from 'node:test';
import assert from 'node:assert/strict';
import { checkCells, sparqlSummary } from '../web/mks2/sparql_panel.js';

test('the collapsed SPARQL line says whether all three sources agree', () => {
  assert.deepEqual(sparqlSummary({ state: 'MATCH', mismatch_count: 0 }), { tone: 'ok', text: '원장·RDF·Neo4j 일치' });
  assert.deepEqual(sparqlSummary({ state: 'MISMATCH', mismatch_count: 2 }), { tone: 'bad', text: '불일치 2항목' });
  assert.equal(sparqlSummary({ state: 'PARTIAL' }).tone, 'warn');
  assert.equal(sparqlSummary({ state: 'NOT_RUN', code: 'PROJECTION_NOT_READY' }).text, '투영 준비 전');
  assert.equal(sparqlSummary({ state: 'ERROR' }).text, '대사 실패');
  assert.equal(sparqlSummary(null).text, '대사 미확인');
});

test('check cells show each source and never invent a Neo4j value', () => {
  assert.deepEqual(checkCells({ key: 'entity_count', ledger: 327, rdf: 327, neo4j: 327 }), ['327', '327', '327']);
  assert.deepEqual(checkCells({ key: 'relationship_count', ledger: 696, rdf: 696, neo4j: null }), ['696', '696', '–']);
  assert.deepEqual(checkCells({ key: 'entity_ids', rdf: { missing_count: 1, extra_count: 0 }, neo4j: null }), ['기준', '누락 1 · 추가 0', '–']);
  assert.deepEqual(checkCells({ key: 'class_counts', groups: 33, ok: true, mismatch_count: 0 }), ['33종', '같음', '같음']);
  assert.deepEqual(checkCells({ key: 'predicate_counts', groups: 48, ok: false, mismatch_count: 2 }), ['48종', '2종 다름', '']);
  assert.deepEqual(checkCells({ key: 'dangling_statements', rdf: 0, expected: 0, ok: true }), ['–', '0', '–']);
});

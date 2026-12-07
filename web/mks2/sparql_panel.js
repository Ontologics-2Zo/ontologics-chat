// SPARQL 패널 (프로젝트 그래프): 저장된 RDF 투영을 SPARQL로 센 값을 같은 버전의 원장·Neo4j와 대사하고,
// 서버에 정해 둔 조회만 실행한다. 값은 /api/mks2/sparql/* 응답만 쓰며 수량·답변·그래프 준비 상태에 쓰지 않는다.

const el = (tag, className = '', text) => {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = String(text);
  return node;
};
const count = value => Number.isFinite(value) ? value.toLocaleString('ko-KR') : '–';
const DIRECTION = { in: '들어옴', out: '나감' };

/** Short status for the collapsed line: tone and text. */
export function sparqlSummary(report) {
  if (!report || typeof report !== 'object') return { tone: 'mute', text: '대사 미확인' };
  if (report.state === 'MATCH') return { tone: 'ok', text: '원장·RDF·Neo4j 일치' };
  if (report.state === 'MISMATCH') return { tone: 'bad', text: `불일치 ${count(report.mismatch_count)}항목` };
  if (report.state === 'PARTIAL') return { tone: 'warn', text: '원장·RDF 일치 · Neo4j 미확인' };
  if (report.state === 'NOT_RUN') return { tone: 'mute', text: '투영 준비 전' };
  return { tone: 'mute', text: '대사 실패' };
}

/** Text for one reconciliation check: [ledger, rdf, neo4j] cells. */
export function checkCells(check) {
  if (check.key === 'entity_ids') {
    const side = diff => diff ? (diff.missing_count || diff.extra_count ? `누락 ${count(diff.missing_count)} · 추가 ${count(diff.extra_count)}` : '같음') : '–';
    return ['기준', side(check.rdf), side(check.neo4j)];
  }
  if (check.key === 'class_counts' || check.key === 'predicate_counts') {
    const all = `${count(check.groups)}종`;
    return check.ok ? [all, '같음', '같음'] : [all, `${count(check.mismatch_count)}종 다름`, ''];
  }
  if (check.expected !== undefined) return ['–', count(check.rdf), '–'];
  return [count(check.ledger), count(check.rdf), check.neo4j == null ? '–' : count(check.neo4j)];
}

function renderCell(value, { labelFor, onFocus }) {
  const td = el('td');
  if (value && typeof value === 'object' && 'entity' in value) {
    const link = el('button', 'entity', labelFor(value.entity) || value.entity);
    link.type = 'button'; link.title = '그래프에서 이 객체 보기';
    link.addEventListener('click', () => onFocus(value.entity));
    td.append(link);
  } else if (value && typeof value === 'object' && 'term' in value) {
    td.append(el('code', '', value.term));
  } else if (typeof value === 'number') {
    td.className = 'num'; td.textContent = count(value);
  } else {
    td.textContent = DIRECTION[value] || (value ?? '');
  }
  return td;
}

function queryText(label, text) {
  const box = el('details', 'mks-sparql-text');
  box.append(el('summary', '', label), el('pre', '', text));
  return box;
}

export function renderQueryResult(target, result, options) {
  target.replaceChildren();
  target.append(el('p', 'mks-sparql-note', result.note));
  if (!result.rows.length) {
    target.append(el('p', 'mks-sparql-empty', '결과 없음'));
  } else {
    const table = el('table'), head = el('tr');
    for (const column of result.columns) head.append(el('th', '', column));
    table.append(head);
    for (const row of result.rows) {
      const tr = el('tr');
      for (const value of row) tr.append(renderCell(value, options));
      table.append(tr);
    }
    target.append(table);
  }
  const more = result.truncated ? ` · 앞 ${count(result.rows.length)}행만 표시` : '';
  target.append(el('small', '', `${count(result.row_count)}행 · ${count(result.elapsed_ms)}ms · v${result.ledger_version ?? '?'}${more}`),
    queryText('질의문 보기', result.sparql));
}

export function mountSparqlPanel(container, report, { api, selected = () => null, labelFor = id => id, onFocus = () => {}, isCurrent = () => true } = {}) {
  const box = el('details', 'mks-sparql');
  const head = el('summary');
  const status = sparqlSummary(report);
  head.append(el('b', '', 'SPARQL 대사'), el('span', `mks-reasoning-pill ${status.tone}`, status.text));
  box.append(head);
  const body = el('div', 'mks-sparql-body');
  if (report && Array.isArray(report.checks)) {
    const rdf = report.rdf || {};
    body.append(el('p', 'mks-sparql-meta', `v${report.ledger_version ?? '?'} · 저장된 RDF 트리플 ${count(rdf.data_triples)} · SPARQL ${count(report.query_count)}개 · ${count(report.elapsed_ms)}ms`));
    const table = el('table', 'mks-sparql-checks'), header = el('tr');
    for (const label of ['항목', '원장', 'RDF (SPARQL)', 'Neo4j', '']) header.append(el('th', '', label));
    table.append(header);
    for (const check of report.checks) {
      const tr = el('tr', check.ok ? '' : 'bad');
      tr.append(el('td', '', check.label));
      for (const text of checkCells(check)) tr.append(el('td', 'num', text));
      tr.append(el('td', check.ok ? 'ok' : 'bad', check.ok ? '일치' : '불일치'));
      table.append(tr);
    }
    body.append(table);
    const mismatches = report.checks.flatMap(check => (check.mismatches || []).map(item => ({ check, item })));
    if (mismatches.length) {
      const list = el('ul', 'mks-sparql-mismatch');
      for (const { check, item } of mismatches) {
        list.append(el('li', '', `${check.label} · ${item.term}: 원장 ${count(item.ledger)} / RDF ${count(item.rdf)} / Neo4j ${item.neo4j == null ? '–' : count(item.neo4j)}`));
      }
      body.append(list);
    }
    if (report.neo4j?.state !== 'READ') body.append(el('p', 'mks-sparql-note', `Neo4j 투영을 읽지 못했습니다 (${report.neo4j?.code || '사유 미확인'}).`));
    body.append(queryText('대사 질의 보기', Object.values(report.queries || {}).join('\n\n')));
  } else if (report?.code) {
    body.append(el('p', 'mks-sparql-note', `대사를 실행하지 않았습니다 (${report.code}).`));
  }

  const catalog = Array.isArray(report?.catalog) ? report.catalog : [];
  if (catalog.length && typeof api === 'function') {
    body.append(el('h4', '', 'SPARQL 조회'));
    const picked = el('p', 'mks-sparql-picked');
    const showPicked = () => { const id = selected(); picked.textContent = id ? `선택 객체: ${labelFor(id) || id}` : '선택 객체 없음 · 그래프에서 객체를 누르면 선택 조회를 쓸 수 있습니다.'; };
    showPicked();
    const buttons = el('div', 'mks-sparql-queries'), result = el('div', 'mks-sparql-result');
    let run = 0;
    for (const item of catalog) {
      const go = el('button', '', item.label);
      go.type = 'button'; go.dataset.query = item.name; go.disabled = !item.available;
      go.title = item.available ? item.note : '현재 T-Box에 이 조회에 필요한 용어가 없습니다.';
      go.addEventListener('click', async () => {
        showPicked();
        const id = item.needs_entity ? selected() : null;
        if (item.needs_entity && !id) { result.replaceChildren(el('p', 'mks-sparql-empty', '그래프에서 객체를 먼저 선택하세요.')); return; }
        const token = ++run;
        for (const other of buttons.children) other.setAttribute('aria-pressed', String(other === go));
        result.replaceChildren(el('p', 'mks-sparql-empty', '조회하고 있습니다.'));
        const params = new URLSearchParams({ name: item.name });
        if (id) params.set('entity', id);
        let data;
        try { data = await api(`/api/mks2/sparql/query?${params}`); }
        catch (error) {
          if (error.name === 'AbortError' || token !== run || !isCurrent()) return;
          result.replaceChildren(el('p', 'mks-sparql-empty', `조회하지 못했습니다 (${error.code || error.message || '오류'}).`));
          return;
        }
        if (token !== run || !isCurrent()) return;
        if (report.ledger_version != null && data.ledger_version !== report.ledger_version) {
          result.replaceChildren(el('p', 'mks-sparql-empty', '원장 버전이 바뀌었습니다. 최신 원장을 조회한 뒤 다시 실행하세요.'));
          return;
        }
        renderQueryResult(result, data, { labelFor, onFocus });
      });
      buttons.append(go);
    }
    box.addEventListener('toggle', showPicked);
    body.append(picked, buttons, result);
  }
  body.append(el('small', '', 'SPARQL 결과는 저장된 RDF 투영을 센 값입니다. 수량·답변에 쓰지 않고 그래프 준비 상태를 바꾸지 않습니다.'));
  box.append(body);
  container.append(box);
  return box;
}

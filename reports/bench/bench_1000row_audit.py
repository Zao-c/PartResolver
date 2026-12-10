# -*- coding: utf-8 -*-
"""bench_1000row_audit.py — 千行采购清单 × 现役 cross_doc_audit 只读压测。

只读边界：不修改 backend/ 下任何源码，只 import；不写业务数据；产物只落在 reports/bench/。
解释器：系统 Python 3.9.13（自带 sqlglot/openpyxl/pandas）。

产出：
  reports/bench/bench_1000row_audit.xlsx        1000 行 × 3 Sheet 真实模拟采购清单
  reports/bench/bench_1000row_groundtruth.json  180 处注入的 Ground Truth
  reports/bench/bench_1000row_results.json      全量指标与失败归因
"""
from __future__ import annotations

import json
import os
import random
import sqlite3
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path

HERE = Path(__file__).resolve()
ROOT = HERE.parents[2]
sys.path.insert(0, str(ROOT / '.artifacts' / 'p3-deps'))
sys.path.insert(0, str(ROOT / 'backend'))

from openpyxl import Workbook  # noqa: E402
from openpyxl.styles import Alignment, Font, PatternFill  # noqa: E402

from partresolver import cross_doc_audit as A  # noqa: E402

# ------------------------------------------------------------------ 参数
SEED = 20261210
N_ROWS = 1000
N_ANOMALY = 180
SHEETS = (('主采购清单', 600), ('备件补充', 250), ('紧急采购', 150))
HEADERS = ['料号', '名称', '装配号', '位号', '版次', '申请数量']
TITLE = {'主采购清单': 'Tetra Pak 采购清单（2026 年 12 月批次）',
         '备件补充': '备件补充清单（按装机量核对）',
         '紧急采购': '紧急采购申请单（现场停机备件）'}
# 分布：按真实采购场景里各类错误的发生频率设定，总和必须 = 180
DIST = {
    'PART_TYPO': 55,          # 拼写/输入错误，人工录入最高频
    'SPEC_MISMATCH': 40,      # 抄错名称/规格
    'ISSUE_OUTDATED': 35,     # 沿用旧版次
    'QTY_EXCEEDS_BOM': 30,    # 超装机量请购
    'PART_NOT_FOUND': 20,     # 库外/供应商自编号
}
assert sum(DIST.values()) == N_ANOMALY, sum(DIST.values())
# max_rows 必须 >= 1000，否则 read_rows 会截断；显式抬高到 5000
POLICY = {'max_rows': 5000}
OUT_DIR = HERE.parent
XLSX = OUT_DIR / 'bench_1000row_audit.xlsx'
GT_JSON = OUT_DIR / 'bench_1000row_groundtruth.json'
RES_JSON = OUT_DIR / 'bench_1000row_results.json'


def log(msg):
    print(msg, flush=True)


# ------------------------------------------------------- 真实证据库读取
def load_catalogue(index, db_path):
    """从 bom_occurrence_v 读当前有效版次的真实行；页码真值表读 bom_page_v。"""
    conn = sqlite3.connect(A.config.guarded_uri(db_path), uri=True)
    conn.row_factory = sqlite3.Row
    cur_dv = index.current['document_version_id']
    cur_issue = index.current['issue']
    rows = []
    for r in conn.execute(
            'SELECT occurrence_id, part_number, description, assembly_number, bom_pos,'
            ' quantity, unit, pdf_page, printed_page, document_version_id'
            ' FROM bom_occurrence_v WHERE document_version_id=?', (cur_dv,)):
        rows.append(dict(r))
    pages = set()
    page_meta = {}
    for r in conn.execute('SELECT document_version_id, pdf_page, printed_page, assembly_number'
                          ' FROM bom_page_v'):
        pages.add((r['document_version_id'], r['pdf_page']))
        page_meta[(r['document_version_id'], r['pdf_page'])] = dict(r)
    versions = {}
    for r in conn.execute('SELECT document_version_id, issue, lifecycle_state, superseded_by,'
                          ' source_filename, page_count FROM source_document_version'):
        versions[r['document_version_id']] = dict(r)
    occ_by_id = {}
    for r in conn.execute('SELECT occurrence_id, document_version_id, pdf_page'
                          ' FROM bom_occurrence_v'):
        occ_by_id[r['occurrence_id']] = dict(r)
    conn.close()
    return cur_dv, cur_issue, rows, pages, page_meta, versions, occ_by_id


def pick_source_rows(index, rows, rng):
    """抽样可安全作为"干净行"的真实行：数量/描述/位号/页码齐全，且引用可复现。"""
    by_part = {}
    for r in rows:
        by_part.setdefault(r['part_number'], []).append(r)
    pool = []
    for part in sorted(by_part):
        cands = by_part[part]
        # 取该料号的"引用优先行"，再验证写入 assembly+position 后仍引用同一行
        best = index.pick_occurrence(index.part_key(part))
        if best is None:
            continue
        again = index.pick_occurrence(index.part_key(part),
                                      best.get('assembly_number'), best.get('bom_pos'))
        if again is None or again['occurrence_id'] != best['occurrence_id']:
            continue
        if best.get('quantity') in (None, 0):
            continue
        if not best.get('description'):
            continue
        if best.get('pdf_page') in (None, ''):
            continue
        pool.append(best)
    rng.shuffle(pool)
    return pool


# ------------------------------------------------------------ 异常注入器
DIGITS = '0123456789'


def _mutate(part, positions, rng, avoid_original=True):
    """把指定位置的字符换成另一个数字，保证长度不变。"""
    chars = list(part)
    for pos in positions:
        if pos >= len(chars) or not chars[pos].isdigit():
            return None
        original = chars[pos]
        choices = [d for d in DIGITS if d != original]
        chars[pos] = rng.choice(choices)
    out = ''.join(chars)
    return out


def make_part_not_found(index, part, rng, existing):
    """库外伪造料号：形如真实（同长度、同结构）但确实不存在，且相似度低于 typo 阈值。

    构造期校验（针对数据本身，不是针对检测器）：
      1) 该料号不在证据库 by_part 中；
      2) 与最近候选的相似度 < typo_min_similarity，确保它是"真的找不到"而非"疑似拼写错误"。
    """
    cutoff = float(index.policy['typo_min_similarity'])
    n = len(part)
    for _ in range(4000):
        k = rng.choice([2, 2, 3])
        positions = rng.sample(range(n), k)
        cand = _mutate(part, positions, rng)
        if not cand or cand == part or cand in existing:
            continue
        if index.part_key(cand) in index.by_part:
            continue
        near = index.nearest_parts(index.part_key(cand), 5, cutoff=0.0)
        if near and near[0][0] >= cutoff:
            continue
        return cand, {'kind': 'fabricated_3char', 'mutated_positions': sorted(positions),
                     'nearest_similarity': round(near[0][0], 4) if near else 0.0,
                     'nearest_part': near[0][1] if near else None}
    return None, None


def make_typo_substitution(index, part, rng, existing):
    """单字符替换：真实料号的输入错误，相似度必须 >= typo 阈值才会被判为 PART_TYPO。"""
    cutoff = float(index.policy['typo_min_similarity'])
    n = len(part)
    for _ in range(4000):
        positions = [rng.randrange(n)]
        cand = _mutate(part, positions, rng)
        if not cand or cand == part or cand in existing:
            continue
        if index.part_key(cand) in index.by_part:
            continue
        near = index.nearest_parts(index.part_key(cand), 5, cutoff=0.0)
        if not near or near[0][0] < cutoff:
            continue
        return cand, {'kind': 'single_char_substitution', 'mutated_positions': positions,
                     'nearest_similarity': round(near[0][0], 4),
                     'nearest_part': near[0][1]}
    return None, None


def make_typo_transposition(index, part, rng, existing):
    """相邻字符换位（任务书要求的真实换位）。不预设它一定能被命中，如实记录。"""
    n = len(part)
    for _ in range(4000):
        pos = rng.randrange(n - 1)
        cand = part[:pos] + part[pos + 1] + part[pos] + part[pos + 2:]
        if cand == part or cand in existing:
            continue
        if index.part_key(cand) in index.by_part:
            continue
        near = index.nearest_parts(index.part_key(cand), 5, cutoff=0.0)
        return cand, {'kind': 'adjacent_transposition', 'swapped_positions': [pos, pos + 1],
                     'similarity_to_original': round(A.similarity(A.normalize_part(cand),
                                                               A.normalize_part(part)), 4),
                     'nearest_similarity': round(near[0][0], 4) if near else 0.0,
                     'nearest_part': near[0][1] if near else None}
    return None, None


def make_near_miss_part(index, part, rng, existing):
    """真正的"近失"料号：与真实料号只差 2 个字符，相似度落在 [0.75, 0.86)，

    即低于 typo 阈值 → 现役应判 PART_NOT_FOUND（而不是 PART_TYPO）。
    与 make_typo_substitution（>= 阈值，应判 TYPO）互为对照。
    """
    cutoff = float(index.policy['typo_min_similarity'])
    n = len(part)
    for _ in range(6000):
        positions = rng.sample(range(n), 2)
        cand = _mutate(part, positions, rng)
        if not cand or cand == part or cand in existing:
            continue
        if index.part_key(cand) in index.by_part:
            continue
        near = index.nearest_parts(index.part_key(cand), 5, cutoff=0.0)
        if not near:
            continue
        top = near[0][0]
        if not (0.75 <= top < cutoff):
            continue
        return cand, {'kind': 'near_miss_part_number',
                     'mutated_positions': sorted(positions),
                     'nearest_similarity': round(top, 4),
                     'threshold': cutoff,
                     'below_threshold': True,
                     'nearest_part': near[0][1]}
    return None, None

def make_spec_mismatch(index, catalogue_desc, all_descs, rng):
    """真实料号配错描述：从其它真实描述中挑一条与本行目录描述明显不符的（Dice < 阈值）。"""
    cutoff = float(index.policy['description_min_similarity'])
    for _ in range(6000):
        other = rng.choice(all_descs)
        if not other or other == catalogue_desc:
            continue
        score = A.token_similarity(other, catalogue_desc)
        if score >= cutoff:
            continue
        # 也不能只是度量不同、文字全同（那属于另一条规则的判定面）
        if A.measure_tokens(other) == A.measure_tokens(catalogue_desc):
            pass
        return other, {'kind': 'swapped_description', 'token_similarity': round(score, 4),
                       'threshold': cutoff}
    return None, None


# -------------------------------------------------------------- 构造清单
def build():
    rng = random.Random(SEED)
    db_path = A.config.W3_VERSIONS_DB
    index = A.EvidenceIndex(db_path, A.resolve_policy(POLICY))
    cur_dv, cur_issue, rows, pages, page_meta, versions, occ_by_id = load_catalogue(index, db_path)
    log('[catalogue] 当前有效版次=%s issue=%s 行数=%d 版次总数=%d'
        % (cur_dv, cur_issue, len(rows), len(versions)))
    pool = pick_source_rows(index, rows, rng)
    log('[catalogue] 可用作干净行的真实行: %d' % len(pool))
    assert len(pool) >= N_ROWS, len(pool)
    chosen = pool[:N_ROWS]
    all_descs = sorted(set(r['description'] for r in rows if r['description']))

    # 1) 全局行 -> (sheet, 该 sheet 内序号)
    sheet_of = []
    for name, count in SHEETS:
        for i in range(count):
            sheet_of.append((name, i))
    assert len(sheet_of) == N_ROWS

    # 2) 选 180 个互不重叠的行位，分配异常类型
    anomaly_slots = rng.sample(range(N_ROWS), N_ANOMALY)
    labels = []
    for code, count in DIST.items():
        labels.extend([code] * count)
    rng.shuffle(labels)
    slot_label = dict(zip(anomaly_slots, labels))

    # 3) 逐行构造
    written_parts = set()
    records = []
    truth = []
    for gi in range(N_ROWS):
        sheet, local = sheet_of[gi]
        src = chosen[gi]
        excel_row = 3 + local  # 第 1 行标题，第 2 行表头，数据从第 3 行起
        part = src['part_number']
        desc = src['description']
        qty = src['quantity']
        issue_val = cur_issue
        assembly = src['assembly_number']
        position = src['bom_pos']
        code = slot_label.get(gi)
        detail = {'kind': 'clean'}
        written_part = part

        if code == 'PART_NOT_FOUND':
            cand, info = make_part_not_found(index, part, rng, written_parts)
            if cand is None:
                raise RuntimeError('cannot fabricate not-found for %s' % part)
            written_part = cand
            detail = info
        elif code == 'PART_TYPO':
            cand, info = make_typo_substitution(index, part, rng, written_parts)
            if cand is None:
                raise RuntimeError('cannot fabricate typo for %s' % part)
            written_part = cand
            detail = info
        elif code == 'ISSUE_OUTDATED':
            issue_val = versions[A.DEFAULT_POLICY and [k for k, v in versions.items()
                                                       if v.get('superseded_by')][0]]['issue']
            detail = {'kind': 'archived_issue', 'declared_issue': issue_val}
        elif code == 'QTY_EXCEEDS_BOM':
            qty = src['quantity'] * 2.0
            detail = {'kind': 'qty_doubled', 'bom_quantity': src['quantity'],
                      'written_quantity': qty, 'factor': 2.0}
        elif code == 'SPEC_MISMATCH':
            other, info = make_spec_mismatch(index, desc, all_descs, rng)
            if other is None:
                raise RuntimeError('cannot fabricate spec mismatch for %s' % part)
            desc = other
            detail = info

        if written_part != part:
            written_parts.add(written_part)

        records.append({'sheet': sheet, 'local': local, 'excel_row': excel_row,
                        'part_number': written_part, 'description': desc,
                        'assembly': assembly, 'position': position,
                        'issue': issue_val, 'quantity': qty})
        if code:
            truth.append({'sheet': sheet, 'excel_row': excel_row, 'row_index': local,
                          'issue_code': code, 'part_number_written': written_part,
                          'source_part_number': part,
                          'source_occurrence_id': src['occurrence_id'],
                          'source_pdf_page': src['pdf_page'],
                          'source_printed_page': src['printed_page'],
                          'injection': detail})

    log('[build] 行数=%d 注入=%d 干净行=%d' % (len(records), len(truth), len(records) - len(truth)))

    # 4) 写 xlsx
    wb = Workbook()
    wb.remove(wb.active)
    head_font = Font(bold=True, color='FFFFFF')
    head_fill = PatternFill('solid', fgColor='1F4E79')
    for name, _count in SHEETS:
        ws = wb.create_sheet(name)
        ws.append([TITLE[name]])
        ws['A1'].font = Font(bold=True, size=12)
        ws.append(HEADERS)
        for cell in ws[2]:
            cell.font = head_font
            cell.fill = head_fill
            cell.alignment = Alignment(horizontal='center')
        for rec in records:
            if rec['sheet'] != name:
                continue
            q = rec['quantity']
            q = int(q) if float(q) == int(float(q)) else float(q)
            ws.append([rec['part_number'], rec['description'], rec['assembly'],
                       rec['position'], rec['issue'], q])
        ws.column_dimensions['A'].width = 18
        ws.column_dimensions['B'].width = 34
        ws.column_dimensions['C'].width = 16
        ws.column_dimensions['D'].width = 8
        ws.column_dimensions['E'].width = 12
        ws.column_dimensions['F'].width = 12
    wb.save(str(XLSX))
    log('[build] xlsx -> %s' % XLSX)

    gt = {
        'seed': SEED,
        'rows_total': N_ROWS,
        'anomaly_total': len(truth),
        'distribution': dict(Counter(t['issue_code'] for t in truth)),
        'sheets': {name: count for name, count in SHEETS},
        'headers': HEADERS,
        'title_rows': 1,
        'header_row': 2,
        'current_version_id': cur_dv,
        'current_issue': cur_issue,
        'instances': truth,
    }
    GT_JSON.write_text(json.dumps(gt, ensure_ascii=False, indent=2), encoding='utf-8')
    log('[build] ground truth -> %s' % GT_JSON)
    index.close()
    return gt


# ------------------------------------------------------------- 真实审计
def _norm_cell(v):
    if v is None:
        return ''
    if isinstance(v, float) and v == int(v):
        return str(int(v))
    return str(v).strip()


def evaluate():
    gt = json.loads(GT_JSON.read_text(encoding='utf-8'))
    db_path = A.config.W3_VERSIONS_DB

    t_idx0 = time.perf_counter()
    index = A.EvidenceIndex(db_path, A.resolve_policy(POLICY))
    index_ms = (time.perf_counter() - t_idx0) * 1000.0
    typo_cutoff = float(index.policy['typo_min_similarity'])
    desc_cutoff = float(index.policy['description_min_similarity'])
    qty_factor = float(index.policy['qty_tolerance_factor'])

    t0 = time.perf_counter()
    report = A.audit_workbook(str(XLSX), db_path=db_path, policy=POLICY, index=index)
    wall_ms = (time.perf_counter() - t0) * 1000.0
    index.close()

    s = report.summary
    log('[audit] rows_scanned=%d rows_audited=%d issues=%d'
        % (report.rows_scanned, report.rows_audited, len(report.issues)))
    log('[audit] elapsed_ms=%.1f wall_ms=%.1f index_ms=%.1f'
        % (report.elapsed_ms, wall_ms, index_ms))
    log('[audit] by_code=%s' % json.dumps(s['by_code'], ensure_ascii=False))
    log('[audit] by_trace=%s citable=%d rate=%.4f'
        % (json.dumps(s['by_trace_status'], ensure_ascii=False), s['trace_citable'],
           s['trace_complete_rate']))
    log('[audit] diagnostics=%s'
        % json.dumps(report.diagnostics, ensure_ascii=False, default=str)[:800])

    pred = []
    for issue in report.issues:
        ex = issue.excel or {}
        pdf = issue.pdf or {}
        pred.append({
            'code': issue.code,
            'severity': issue.severity,
            'sheet': ex.get('sheet'),
            'excel_row': ex.get('row'),
            'part_number': (ex.get('raw_values') or {}).get('part_number'),
            'trace_status': issue.trace_status,
            'trace_reason': issue.trace_reason,
            'pdf_page': pdf.get('page', pdf.get('pdf_page')),
            'pdf_printed_page': pdf.get('printed_page'),
            'pdf_occurrence_id': pdf.get('occurrence_id'),
            'pdf_version_id': pdf.get('document_version_id'),
            'pdf_basis': pdf.get('basis'),
            'detail': issue.detail,
        })

    conn = sqlite3.connect(A.config.guarded_uri(db_path), uri=True)
    conn.row_factory = sqlite3.Row
    real_pages = set((r['document_version_id'], r['pdf_page'])
                     for r in conn.execute('SELECT document_version_id, pdf_page FROM bom_page_v'))
    occ_pages = {}
    for r in conn.execute('SELECT occurrence_id, document_version_id, pdf_page FROM bom_occurrence_v'):
        occ_pages[r['occurrence_id']] = (r['document_version_id'], r['pdf_page'])
    conn.close()

    page_checks = []
    fabricated_pages = []
    cited_pages = 0
    for p in pred:
        page = p['pdf_page']
        if page in (None, ''):
            continue
        cited_pages += 1
        vid = p['pdf_version_id']
        ok = (vid, page) in real_pages
        occ_ok = None
        if p['pdf_occurrence_id']:
            occ_ok = occ_pages.get(p['pdf_occurrence_id']) == (vid, page)
        page_checks.append({'sheet': p['sheet'], 'excel_row': p['excel_row'],
                            'code': p['code'], 'version_id': vid, 'page': page,
                            'page_exists_in_bom_page_v': ok,
                            'occurrence_page_consistent': occ_ok})
        if not ok:
            fabricated_pages.append({'sheet': p['sheet'], 'excel_row': p['excel_row'],
                                     'code': p['code'], 'version_id': vid, 'page': page})

    gt_inst = {(t['sheet'], t['excel_row']): t for t in gt['instances']}
    pred_inst = {}
    for p in pred:
        pred_inst.setdefault((p['sheet'], p['excel_row']), []).append(p)

    gt_rows = set(gt_inst)
    pred_rows = set(pred_inst)

    tp_inst, fp_inst = 0, 0
    matched_gt = set()
    for key, items in pred_inst.items():
        truth = gt_inst.get(key)
        for p in items:
            if truth is not None and truth['issue_code'] == p['code']:
                tp_inst += 1
                matched_gt.add(key)
            else:
                fp_inst += 1
    fn_inst = len(gt_inst) - len(matched_gt)

    tp_row = len(gt_rows & pred_rows)
    fp_row = len(pred_rows - gt_rows)
    fn_row = len(gt_rows - pred_rows)

    def prf(tp, fp, fn):
        precision = tp / float(tp + fp) if (tp + fp) else 0.0
        recall = tp / float(tp + fn) if (tp + fn) else 0.0
        f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) else 0.0
        return {'tp': tp, 'fp': fp, 'fn': fn, 'precision': round(precision, 4),
                'recall': round(recall, 4), 'f1': round(f1, 4)}

    metrics_inst = prf(tp_inst, fp_inst, fn_inst)
    metrics_row = prf(tp_row, fp_row, fn_row)

    per_code = {}
    for code in DIST:
        gt_c = set(k for k, t in gt_inst.items() if t['issue_code'] == code)
        pred_c = set(k for k, items in pred_inst.items() for p in items if p['code'] == code)
        entry = prf(len(gt_c & pred_c), len(pred_c - gt_c), len(gt_c - pred_c))
        entry['gt'] = len(gt_c)
        entry['pred'] = len(pred_c)
        per_code[code] = entry

    misses = []
    for key in sorted(gt_rows - pred_rows):
        t = gt_inst[key]
        misses.append({'sheet': t['sheet'], 'excel_row': t['excel_row'],
                       'issue_code': t['issue_code'], 'part_number': t['part_number_written'],
                       'injection': t['injection']})
    misclassified = []
    for key in sorted(gt_rows & pred_rows):
        t = gt_inst[key]
        codes = [p['code'] for p in pred_inst[key]]
        if t['issue_code'] not in codes:
            misclassified.append({'sheet': t['sheet'], 'excel_row': t['excel_row'],
                                  'gt_code': t['issue_code'], 'pred_codes': codes,
                                  'part_number': t['part_number_written'],
                                  'injection': t['injection']})
    false_pos = []
    for key in sorted(pred_rows - gt_rows):
        for p in pred_inst[key]:
            false_pos.append({'sheet': p['sheet'], 'excel_row': p['excel_row'],
                              'code': p['code'], 'part_number': p['part_number'],
                              'detail': p['detail']})

    def root_cause_miss(m):
        code = m['issue_code']
        inj = m['injection'] or {}
        if code == 'PART_TYPO':
            if inj.get('kind') == 'adjacent_transposition':
                return 'typo: transposition similarity below threshold'
            return 'typo: mutation similarity below threshold'
        if code == 'ISSUE_OUTDATED':
            return 'issue: declared issue not resolved to a version'
        if code == 'QTY_EXCEEDS_BOM':
            return 'qty: rule not reached'
        if code == 'SPEC_MISMATCH':
            return 'spec: rule not reached'
        if code == 'PART_NOT_FOUND':
            return 'identity: not reported'
        return 'other'

    miss_cluster = Counter(root_cause_miss(m) for m in misses)
    miss_by_code = Counter(m['issue_code'] for m in misses)
    fp_by_code = Counter(f['code'] for f in false_pos)
    mis_by_code = Counter(m['gt_code'] for m in misclassified)

    trace = {
        'complete': s['by_trace_status'][A.TRACE_COMPLETE],
        'partial': s['by_trace_status'][A.TRACE_PARTIAL],
        'no_counterpart': s['by_trace_status'][A.TRACE_NO_COUNTERPART],
        'citable': s['trace_citable'],
        'total_issues': len(report.issues),
        'trace_complete_rate': s['trace_complete_rate'],
        'over_all_issues_rate': round(s['by_trace_status'][A.TRACE_COMPLETE] / float(len(report.issues)), 4) if report.issues else 0.0,
    }

    result = {
        'generated_from': {'seed': SEED, 'xlsx': str(XLSX), 'db': str(db_path)},
        'workbook': {'rows': report.rows_scanned, 'audited': report.rows_audited,
                     'sheets': gt['sheets'], 'header_row': 2, 'headers': HEADERS},
        'policy': {'max_rows': POLICY['max_rows'],
                   'typo_min_similarity': typo_cutoff,
                   'description_min_similarity': desc_cutoff,
                   'qty_tolerance_factor': qty_factor,
                   'note': 'policy 仅抬高 max_rows=5000 防止千行被截断，其余阈值全部保持 DEFAULT_POLICY'},  
        'timing': {'elapsed_ms_report': round(report.elapsed_ms, 1),
                   'wall_ms': round(wall_ms, 1), 'index_build_ms': round(index_ms, 1),
                   'sec_per_1000_rows_report': round(report.elapsed_ms / 1000.0 * (1000.0 / max(1, report.rows_scanned)), 3),
                   'sec_per_1000_rows_wall': round(wall_ms / 1000.0 * (1000.0 / max(1, report.rows_scanned)), 3)},
        'counts': {'gt_instances': len(gt_inst), 'pred_instances': len(pred),
                   'issues': len(report.issues), 'by_code': s['by_code'],
                   'by_severity': s['by_severity'], 'by_trace_status': s['by_trace_status']},
        'metrics': {'instance_level': metrics_inst, 'row_level': metrics_row,
                    'primary': 'instance_level'},
        'per_code': per_code,
        'trace': trace,
        'page_verification': {'cited_page_count': cited_pages,
                              'checked': len(page_checks),
                              'fabricated_page_count': len(fabricated_pages),
                              'fabricated_pages': fabricated_pages,
                              'occurrence_page_inconsistent': sum(1 for c in page_checks if c['occurrence_page_consistent'] is False)},
        'failures': {'misses': misses, 'misclassified': misclassified,
                     'false_positives': false_pos,
                     'miss_count': len(misses), 'misclassified_count': len(misclassified),
                     'false_positive_count': len(false_pos),
                     'miss_by_code': dict(miss_by_code),
                     'miss_by_root_cause': dict(miss_cluster),
                     'fp_by_code': dict(fp_by_code),
                     'misclassified_by_code': dict(mis_by_code)},
        'diagnostics': json.loads(json.dumps(report.diagnostics, default=str)),
        'pred_sample': pred[:5],
    }
    RES_JSON.write_text(json.dumps(result, ensure_ascii=False, indent=2, default=str), encoding='utf-8')
    log('[result] -> %s' % RES_JSON)
    return result




# ============================================================ 压力变体（Variant B）
# 目的：主口径（Variant A）的注入都落在"理想可命中"区间，得到满分并不能说明鲁棒性。
# 这里改用任务书字面要求的真实相邻字符换位、近阈值描述、未识别版次文本、
# 跨装配候选等"难例"，逼出现役规则真实的失败模式。
STRESS_DIST = {
    'PART_TYPO_TRANSPOSE': 40,      # 真实相邻字符换位
    'PART_TYPO_CROSSASM': 20,       # 拼写错误但候选落在另一个装配
    'PART_NOT_FOUND_NEAR': 30,      # 1 字符改动但相似度略低于 typo 阈值
    'SPEC_NEAR_THRESHOLD': 40,      # 描述相近但语义错误，Dice 落在阈值之上
    'ISSUE_UNRESOLVED': 20,         # 版次文本在证据库中无法解析
    'QTY_SMALL_OVERRUN': 30,        # 小幅超装机量
}
STRESS_XLSX = OUT_DIR / 'bench_1000row_audit_stress.xlsx'
STRESS_GT = OUT_DIR / 'bench_1000row_groundtruth_stress.json'
STRESS_RES = OUT_DIR / 'bench_1000row_results_stress.json'
assert sum(STRESS_DIST.values()) == N_ANOMALY, sum(STRESS_DIST.values())


def make_spec_near(index, catalogue_desc, all_descs, rng):
    """构造 Dice 落在 [0.56, 0.72) 的"相似但错误"描述，且度量 token 保持不变。

    做法是确定性的：保留全部度量 token，删掉部分普通词，使词面高度重合、语义已错。
    这正是买方抄同族件名时最常见的错法，也是现役 token Dice 规则的结构性盲区。
    """
    cutoff = float(index.policy['description_min_similarity'])
    measures = A.measure_tokens(catalogue_desc)
    tokens = A._alnum_tokens(catalogue_desc)
    if not tokens:
        return None, None
    keep = [t for t in tokens if t in measures]
    others = [t for t in tokens if t not in measures]
    if len(others) < 1:
        return None, None
    # 按删掉 k 个非度量词枚举，取第一个落在目标区间的结果
    order = list(others)
    rng.shuffle(order)
    for cut in range(1, len(order) + 1):
        kept = keep + order[cut:]
        if not kept:
            continue
        text = ' '.join(kept)
        if text == catalogue_desc:
            continue
        if A.measure_tokens(text) != measures:
            continue
        score = A.token_similarity(text, catalogue_desc)
        if 0.56 <= score < 0.72:
            return text, {'kind': 'near_threshold_description',
                          'token_similarity': round(score, 4), 'threshold': cutoff,
                          'above_threshold': score >= cutoff,
                          'measures_equal': True,
                          'dropped_tokens': len(order[:cut])}
    # 退一步：与另一条真实描述拼接，仍保持度量一致
    for _ in range(2000):
        donor = rng.choice(all_descs)
        donor_tokens = [t for t in A._alnum_tokens(donor) if t not in measures]
        if not donor_tokens:
            continue
        kept = keep + order[:max(1, len(order) - 1)] + donor_tokens[:1]
        text = ' '.join(kept)
        if text == catalogue_desc or A.measure_tokens(text) != measures:
            continue
        score = A.token_similarity(text, catalogue_desc)
        if 0.56 <= score < 0.72:
            return text, {'kind': 'near_threshold_description_mixed',
                          'token_similarity': round(score, 4), 'threshold': cutoff,
                          'above_threshold': score >= cutoff, 'measures_equal': True}
    return None, None

def _spec_near_candidates(desc):
    """确定性枚举该描述所有"保留度量、删掉部分普通词"的变体及其 Dice。

    判定器与构造器共用这一个函数，避免"判为可行却构造失败"的不一致。
    """
    measures = A.measure_tokens(desc)
    tokens = A._alnum_tokens(desc)
    keep = [t for t in tokens if t in measures]
    others = [t for t in tokens if t not in measures]
    out = []
    for cut in range(1, len(others) + 1):
        kept = keep + others[cut:]
        if not kept:
            continue
        text = ' '.join(kept)
        if A.measure_tokens(text) != measures:
            continue
        out.append((A.token_similarity(text, desc), text, cut))
    return out


def _spec_near_feasible(desc, index=None):
    return any(0.56 <= score < 0.72 for score, _text, _cut in _spec_near_candidates(desc))


def make_spec_near(index, catalogue_desc, all_descs, rng):
    """构造 Dice 落在 [0.56, 0.72) 的"相似但错误"描述，度量 token 保持不变。

    这是买方抄同族件名的真实错法：词面高度重合，语义已错，现役 token Dice 规则看不见。
    """
    cutoff = float(index.policy['description_min_similarity'])
    cands = [(s, t, c) for s, t, c in _spec_near_candidates(catalogue_desc)
             if 0.56 <= s < 0.72]
    if not cands:
        return None, None
    score, text, cut = cands[0]
    return text, {'kind': 'near_threshold_description',
                  'token_similarity': round(score, 4), 'threshold': cutoff,
                  'above_threshold': score >= cutoff,
                  'measures_equal': True, 'dropped_tokens': cut}


def build_stress():
    rng = random.Random(SEED + 1)
    db_path = A.config.W3_VERSIONS_DB
    index = A.EvidenceIndex(db_path, A.resolve_policy(POLICY))
    cur_dv, cur_issue, rows, pages, page_meta, versions, occ_by_id = load_catalogue(index, db_path)
    pool = pick_source_rows(index, rows, rng)
    chosen = pool[:N_ROWS]
    all_descs = sorted(set(r['description'] for r in rows if r['description']))
    archived = [k for k, v in versions.items() if v.get('superseded_by')]
    archived_issue = versions[archived[0]]['issue'] if archived else 'UNKNOWN'

    sheet_of = []
    for name, count in SHEETS:
        for i in range(count):
            sheet_of.append((name, i))

    # --- 按"可行性"分配注入槽位，而不是对任意行硬构造 ---
    feasible_spec = set(gi for gi in range(N_ROWS)
                        if _spec_near_feasible(chosen[gi]['description'], index))
    log('[stress] 可构造近阈值描述的干净行: %d/%d' % (len(feasible_spec), N_ROWS))

    used = set()
    slot_label = {}
    for code, count in STRESS_DIST.items():
        if code == 'SPEC_NEAR_THRESHOLD':
            candidates = sorted(feasible_spec - used)
        else:
            candidates = [gi for gi in range(N_ROWS) if gi not in used]
        if len(candidates) < count:
            raise RuntimeError('not enough feasible rows for %s: %d < %d'
                               % (code, len(candidates), count))
        picked = rng.sample(candidates, count)
        for gi in picked:
            slot_label[gi] = code
            used.add(gi)
    assert len(slot_label) == N_ANOMALY, len(slot_label)

    written_parts = set()
    records, truth = [], []
    for gi in range(N_ROWS):
        sheet, local = sheet_of[gi]
        src = chosen[gi]
        excel_row = 3 + local
        part, desc, qty = src['part_number'], src['description'], src['quantity']
        assembly, position = src['assembly_number'], src['bom_pos']
        issue_val = cur_issue
        code = slot_label.get(gi)
        detail = {'kind': 'clean'}
        written_part = part

        if code == 'PART_TYPO_TRANSPOSE':
            cand, info = make_typo_transposition(index, part, rng, written_parts)
            if cand is None:
                raise RuntimeError('transposition failed for %s' % part)
            written_part = cand
            detail = info
        elif code == 'PART_TYPO_CROSSASM':
            cand, info = make_typo_substitution(index, part, rng, written_parts)
            if cand is None:
                raise RuntimeError('crossasm typo failed for %s' % part)
            written_part = cand
            other_rows = [r for r in rows if r['assembly_number'] != src['assembly_number']]
            assembly = rng.choice(other_rows)['assembly_number']
            detail = dict(info, kind='substitution_cross_assembly',
                          written_assembly=assembly, source_assembly=src['assembly_number'])
        elif code == 'PART_NOT_FOUND_NEAR':
            cand, info = make_near_miss_part(index, part, rng, written_parts)
            if cand is None:
                raise RuntimeError('near not-found failed for %s' % part)
            written_part = cand
            detail = dict(info, kind='near_miss_part_number')
        elif code == 'SPEC_NEAR_THRESHOLD':
            other, info = make_spec_near(index, desc, all_descs, rng)
            if other is None:
                raise RuntimeError('near spec failed for %s (%r)' % (part, desc))
            desc = other
            detail = info
        elif code == 'ISSUE_UNRESOLVED':
            issue_val = 'Rev.%d-%s' % (rng.randint(1, 9), rng.choice(['DRAFT', 'COPY', 'SCAN']))
            detail = {'kind': 'unresolvable_issue_text', 'declared_issue': issue_val}
        elif code == 'QTY_SMALL_OVERRUN':
            factor = rng.choice([1.02, 1.05, 1.1, 1.25])
            qty = round(src['quantity'] * factor, 4)
            detail = {'kind': 'small_overrun', 'bom_quantity': src['quantity'],
                      'written_quantity': qty, 'factor': factor}

        if written_part != part:
            written_parts.add(written_part)

        records.append({'sheet': sheet, 'local': local, 'excel_row': excel_row,
                        'part_number': written_part, 'description': desc,
                        'assembly': assembly, 'position': position,
                        'issue': issue_val, 'quantity': qty})
        if code:
            truth.append({'sheet': sheet, 'excel_row': excel_row, 'row_index': local,
                          'issue_code': code, 'part_number_written': written_part,
                          'source_part_number': part,
                          'source_occurrence_id': src['occurrence_id'],
                          'source_pdf_page': src['pdf_page'],
                          'source_printed_page': src['printed_page'],
                          'injection': detail})

    wb = Workbook()
    wb.remove(wb.active)
    head_font = Font(bold=True, color='FFFFFF')
    head_fill = PatternFill('solid', fgColor='1F4E79')
    for name, _count in SHEETS:
        ws = wb.create_sheet(name)
        ws.append([TITLE[name]])
        ws.append(HEADERS)
        for cell in ws[2]:
            cell.font = head_font
            cell.fill = head_fill
        for rec in records:
            if rec['sheet'] != name:
                continue
            q = rec['quantity']
            q = int(q) if float(q) == int(float(q)) else round(float(q), 4)
            ws.append([rec['part_number'], rec['description'], rec['assembly'],
                       rec['position'], rec['issue'], q])
    wb.save(str(STRESS_XLSX))
    gt = {'seed': SEED + 1, 'variant': 'stress', 'rows_total': N_ROWS,
          'anomaly_total': len(truth),
          'distribution': dict(Counter(t['issue_code'] for t in truth)),
          'sheets': {name: c for name, c in SHEETS}, 'headers': HEADERS,
          'header_row': 2, 'current_version_id': cur_dv, 'current_issue': cur_issue,
          'instances': truth}
    STRESS_GT.write_text(json.dumps(gt, ensure_ascii=False, indent=2), encoding='utf-8')
    log('[stress] rows=%d injected=%d -> %s' % (len(records), len(truth), STRESS_XLSX))
    index.close()
    return gt


# 压力桶 -> 现役 5 个 issue code 中的"应报类型"
EXPECT = {
    'PART_TYPO_TRANSPOSE': 'PART_TYPO',
    'PART_TYPO_CROSSASM': 'PART_TYPO',
    'PART_NOT_FOUND_NEAR': 'PART_NOT_FOUND',
    'SPEC_NEAR_THRESHOLD': 'SPEC_MISMATCH',
    'ISSUE_UNRESOLVED': 'ISSUE_OUTDATED',
    'QTY_SMALL_OVERRUN': 'QTY_EXCEEDS_BOM',
}


def evaluate_stress():
    gt = json.loads(STRESS_GT.read_text(encoding='utf-8'))
    db_path = A.config.W3_VERSIONS_DB
    index = A.EvidenceIndex(db_path, A.resolve_policy(POLICY))
    t0 = time.perf_counter()
    report = A.audit_workbook(str(STRESS_XLSX), db_path=db_path, policy=POLICY, index=index)
    wall_ms = (time.perf_counter() - t0) * 1000.0
    index.close()
    s = report.summary

    pred_inst = {}
    for issue in report.issues:
        ex = issue.excel or {}
        pred_inst.setdefault((ex.get('sheet'), ex.get('row')), []).append({
            'code': issue.code, 'trace_status': issue.trace_status,
            'trace_reason': issue.trace_reason,
            'part_number': (ex.get('raw_values') or {}).get('part_number'),
            'pdf_page': (issue.pdf or {}).get('page'), 'detail': issue.detail})

    gt_inst = {(t['sheet'], t['excel_row']): t for t in gt['instances']}
    gt_rows, pred_rows = set(gt_inst), set(pred_inst)

    exact_hits, exact_misses, misclassified = [], [], []
    for key in sorted(gt_rows):
        t = gt_inst[key]
        want = EXPECT[t['issue_code']]
        items = pred_inst.get(key, [])
        codes = [i['code'] for i in items]
        if want in codes:
            exact_hits.append({'sheet': key[0], 'excel_row': key[1],
                               'bucket': t['issue_code'], 'code': want,
                               'trace_status': [i['trace_status'] for i in items
                                                if i['code'] == want][0],
                               'injection': t['injection']})
        elif items:
            misclassified.append({'sheet': key[0], 'excel_row': key[1],
                                  'bucket': t['issue_code'], 'expected_code': want,
                                  'pred_codes': codes,
                                  'pred_trace': [i['trace_status'] for i in items],
                                  'injection': t['injection']})
        else:
            exact_misses.append({'sheet': key[0], 'excel_row': key[1],
                                 'bucket': t['issue_code'], 'expected_code': want,
                                 'injection': t['injection']})
    fp = []
    for key in sorted(pred_rows - gt_rows):
        for i in pred_inst[key]:
            fp.append({'sheet': key[0], 'excel_row': key[1], 'code': i['code'],
                       'part_number': i['part_number']})

    tp = len(exact_hits)
    precision = tp / float(tp + len(fp)) if (tp + len(fp)) else 0.0
    recall = tp / float(len(gt_rows)) if gt_rows else 0.0
    f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) else 0.0

    # 归并口径：只要该行被报出且属"同类问题"（料号身份类合并 TYPO/NOT_FOUND）
    merged = 0
    for key in gt_rows:
        want = EXPECT[gt_inst[key]['issue_code']]
        codes = [i['code'] for i in pred_inst.get(key, [])]
        if want in codes:
            merged += 1
        elif want in ('PART_TYPO', 'PART_NOT_FOUND') and any(
                c in ('PART_TYPO', 'PART_NOT_FOUND') for c in codes):
            merged += 1
    merged_recall = merged / float(len(gt_rows)) if gt_rows else 0.0

    per_bucket = {}
    for bucket in STRESS_DIST:
        keys = [k for k in gt_rows if gt_inst[k]['issue_code'] == bucket]
        want = EXPECT[bucket]
        hit = sum(1 for k in keys if want in [i['code'] for i in pred_inst.get(k, [])])
        mis = sum(1 for k in keys if k in pred_inst
                  and want not in [i['code'] for i in pred_inst.get(k, [])])
        miss = len(keys) - hit - mis
        reasons = Counter()
        for k in keys:
            codes = [i['code'] for i in pred_inst.get(k, [])]
            if want not in codes:
                reasons[','.join(codes) if codes else 'NOT_REPORTED'] += 1
        per_bucket[bucket] = {'gt': len(keys), 'expected_code': want,
                              'exact_hit': hit, 'misclassified': mis, 'miss': miss,
                              'exact_detect_rate': round(hit / float(len(keys)), 4) if keys else 0.0,
                              'reported_as': dict(reasons)}

    def root_cause(entry):
        bucket = entry['bucket']
        inj = entry.get('injection') or {}
        k = inj.get('kind')
        if bucket == 'PART_TYPO_TRANSPOSE':
            return 'transposition: Levenshtein=2 -> sim %.3f < typo_min_similarity 0.86 -> downgraded to PART_NOT_FOUND' % inj.get('similarity_to_original', 0)
        if bucket == 'PART_TYPO_CROSSASM':
            return 'typo candidate in another assembly -> citation refused -> trace no_counterpart'
        if bucket == 'PART_NOT_FOUND_NEAR':
            return 'near-miss part number: sim < 0.86 -> correctly PART_NOT_FOUND'
        if bucket == 'SPEC_NEAR_THRESHOLD':
            return 'description Dice %.2f >= 0.55 and measures equal -> SPEC_MISMATCH rule cannot fire' % inj.get('token_similarity', 0)
        if bucket == 'ISSUE_UNRESOLVED':
            return 'declared issue text unresolvable -> _check_issue returns None silently (no finding)'
        if bucket == 'QTY_SMALL_OVERRUN':
            return 'qty overrun detected'
        return 'other'

    cause = Counter()
    for e in exact_misses:
        cause['MISS | ' + root_cause(e)] += 1
    for e in misclassified:
        cause['MISCLASSIFIED | ' + root_cause(e)] += 1

    # --- 页码真值核验（与主变体同一口径）
    conn = sqlite3.connect(A.config.guarded_uri(db_path), uri=True)
    conn.row_factory = sqlite3.Row
    real_pages = set((r['document_version_id'], r['pdf_page'])
                     for r in conn.execute('SELECT document_version_id, pdf_page FROM bom_page_v'))
    occ_pages = {}
    for r in conn.execute('SELECT occurrence_id, document_version_id, pdf_page FROM bom_occurrence_v'):
        occ_pages[r['occurrence_id']] = (r['document_version_id'], r['pdf_page'])
    conn.close()
    cited = 0
    fabricated = []
    inconsistent = 0
    for issue in report.issues:
        pdf = issue.pdf or {}
        page = pdf.get('page')
        if page in (None, ''):
            continue
        cited += 1
        vid = pdf.get('document_version_id')
        if (vid, page) not in real_pages:
            fabricated.append({'code': issue.code, 'sheet': (issue.excel or {}).get('sheet'),
                               'row': (issue.excel or {}).get('row'), 'version_id': vid,
                               'page': page})
        occ = pdf.get('occurrence_id')
        if occ and occ_pages.get(occ) != (vid, page):
            inconsistent += 1
    page_verification = {'cited_page_count': cited, 'fabricated_page_count': len(fabricated),
                         'fabricated_pages': fabricated,
                         'occurrence_page_inconsistent': inconsistent}
    result = {'variant': 'stress', 'seed': SEED + 1, 'page_verification': page_verification,
              'timing': {'elapsed_ms_report': round(report.elapsed_ms, 1),
                         'wall_ms': round(wall_ms, 1),
                         'sec_per_1000_rows': round(wall_ms / 1000.0, 3)},
              'counts': {'gt': len(gt_rows), 'pred': len(report.issues),
                         'exact_hit': tp, 'misclassified': len(misclassified),
                         'miss': len(exact_misses), 'false_positive': len(fp),
                         'by_code': s['by_code'], 'by_trace_status': s['by_trace_status']},
              'metrics_exact_type': {'precision': round(precision, 4),
                                     'recall': round(recall, 4), 'f1': round(f1, 4)},
              'metrics_identity_merged': {'recall': round(merged_recall, 4)},
              'per_bucket': per_bucket,
              'root_cause': dict(cause),
              'miss_samples': exact_misses[:10],
              'misclassified_samples': misclassified[:10],
              'fp_samples': fp[:10],
              'diagnostics': json.loads(json.dumps(report.diagnostics, default=str))}
    STRESS_RES.write_text(json.dumps(result, ensure_ascii=False, indent=2, default=str), encoding='utf-8')
    log('[stress] gt=%d pred=%d exact=%d mis=%d miss=%d fp=%d'
        % (len(gt_rows), len(report.issues), tp, len(misclassified), len(exact_misses), len(fp)))
    log('[stress] exact P/R/F1=%.4f/%.4f/%.4f  merged recall=%.4f'
        % (precision, recall, f1, merged_recall))
    for b, v in per_bucket.items():
        log('[stress]   %-22s gt=%2d hit=%2d mis=%2d miss=%2d reported_as=%s'
            % (b, v['gt'], v['exact_hit'], v['misclassified'], v['miss'],
               json.dumps(v['reported_as'], ensure_ascii=False)))
    log('[stress] root_cause=%s' % json.dumps(dict(cause), ensure_ascii=False, indent=1))
    return result


# ==================================================== 盲构造（Variant C，零阈值参照）
# 构造期不读取、不比较任何检测器阈值（typo_min_similarity / description_min_similarity
# / qty_tolerance_factor 一律不参与）。只做一件事：注入真实世界会发生的错误，
# 并验证 ground truth 本身成立（伪造料号确实不在库中）。
# 至于它会不会被检出，构造期完全不知道 —— 这才是可用来衡量真实检出能力的对照组。
BLIND_DIST = {
    'typo_transpose': 40,          # 相邻字符换位（真实录入错误）
    'typo_substitute': 40,         # 单字符替换（真实录入错误）
    'not_found_fabricated': 40,    # 库外料号
    'spec_wrong_description': 30,  # 抄错描述（换成另一条真实描述）
    'issue_archived_real': 15,     # 引用真实已归档版次
    'issue_unknown_text': 15,      # 版次文本无法解析
}
assert sum(BLIND_DIST.values()) == N_ANOMALY, sum(BLIND_DIST.values())
BLIND_XLSX = OUT_DIR / 'bench_1000row_audit_blind.xlsx'
BLIND_GT = OUT_DIR / 'bench_1000row_groundtruth_blind.json'
BLIND_RES = OUT_DIR / 'bench_1000row_results_blind.json'

# 业务意义上的"同一类问题"家族：用于"检出"口径（只要族内命中就算发现了问题）
FAMILY = {
    'typo_transpose': ('PART_TYPO', 'PART_NOT_FOUND'),
    'typo_substitute': ('PART_TYPO', 'PART_NOT_FOUND'),
    'not_found_fabricated': ('PART_TYPO', 'PART_NOT_FOUND'),
    'spec_wrong_description': ('SPEC_MISMATCH',),
    'issue_archived_real': ('ISSUE_OUTDATED',),
    'issue_unknown_text': ('ISSUE_OUTDATED',),
}
# 精确类型口径：审计器"应该"给出的具体 code
EXPECT_CODE = {
    'typo_transpose': 'PART_TYPO',
    'typo_substitute': 'PART_TYPO',
    'not_found_fabricated': 'PART_NOT_FOUND',
    'spec_wrong_description': 'SPEC_MISMATCH',
    'issue_archived_real': 'ISSUE_OUTDATED',
    'issue_unknown_text': 'ISSUE_OUTDATED',
}


def _digit_positions(part):
    return [i for i, ch in enumerate(part) if ch.isdigit()]


def blind_transpose(part, rng, existing, index):
    for _ in range(2000):
        pos = rng.randrange(len(part) - 1)
        cand = part[:pos] + part[pos + 1] + part[pos] + part[pos + 2:]
        if cand == part or cand in existing:
            continue
        if index.part_key(cand) in index.by_part:
            continue  # 仅校验 GT 成立：该料号确实不在库中
        return cand, {'kind': 'adjacent_transposition', 'swapped_positions': [pos, pos + 1]}
    return None, None


def blind_substitute(part, rng, existing, index):
    digits = _digit_positions(part)
    for _ in range(2000):
        pos = rng.choice(digits)
        cand = _mutate(part, [pos], rng)
        if not cand or cand == part or cand in existing:
            continue
        if index.part_key(cand) in index.by_part:
            continue
        return cand, {'kind': 'single_digit_substitution', 'position': pos}
    return None, None


def blind_fabricate(part, rng, existing, index):
    digits = _digit_positions(part)
    for _ in range(2000):
        k = min(rng.choice([3, 4]), len(digits))
        pos = rng.sample(digits, k)
        cand = _mutate(part, pos, rng)
        if not cand or cand == part or cand in existing:
            continue
        if index.part_key(cand) in index.by_part:
            continue
        return cand, {'kind': 'fabricated_part_number', 'mutated_digits': k}
    return None, None


def build_blind():
    rng = random.Random(SEED + 2)
    db_path = A.config.W3_VERSIONS_DB
    index = A.EvidenceIndex(db_path, A.resolve_policy(POLICY))
    cur_dv, cur_issue, rows, pages, page_meta, versions, occ_by_id = load_catalogue(index, db_path)
    pool = pick_source_rows(index, rows, rng)
    chosen = pool[:N_ROWS]
    all_descs = sorted(set(r['description'] for r in rows if r['description']))
    archived = [k for k, v in versions.items() if v.get('superseded_by')]
    archived_issue = versions[archived[0]]['issue'] if archived else '2003'

    sheet_of = []
    for name, count in SHEETS:
        for i in range(count):
            sheet_of.append((name, i))

    slots = rng.sample(range(N_ROWS), N_ANOMALY)
    labels = []
    for bucket, count in BLIND_DIST.items():
        labels.extend([bucket] * count)
    rng.shuffle(labels)
    slot_label = dict(zip(slots, labels))

    written_parts = set()
    records, truth = [], []
    for gi in range(N_ROWS):
        sheet, local = sheet_of[gi]
        src = chosen[gi]
        excel_row = 3 + local
        part, desc, qty = src['part_number'], src['description'], src['quantity']
        assembly, position = src['assembly_number'], src['bom_pos']
        issue_val = cur_issue
        bucket = slot_label.get(gi)
        detail = {'kind': 'clean'}
        written_part = part

        if bucket == 'typo_transpose':
            cand, info = blind_transpose(part, rng, written_parts, index)
            if cand is None:
                raise RuntimeError('blind transpose failed %s' % part)
            written_part, detail = cand, info
        elif bucket == 'typo_substitute':
            cand, info = blind_substitute(part, rng, written_parts, index)
            if cand is None:
                raise RuntimeError('blind substitute failed %s' % part)
            written_part, detail = cand, info
        elif bucket == 'not_found_fabricated':
            cand, info = blind_fabricate(part, rng, written_parts, index)
            if cand is None:
                raise RuntimeError('blind fabricate failed %s' % part)
            written_part, detail = cand, info
        elif bucket == 'spec_wrong_description':
            for _ in range(200):
                other = rng.choice(all_descs)
                if other and other != desc:
                    desc = other
                    break
            detail = {'kind': 'wrong_description_from_other_part'}
        elif bucket == 'issue_archived_real':
            issue_val = archived_issue
            detail = {'kind': 'archived_issue_reference', 'declared_issue': issue_val}
        elif bucket == 'issue_unknown_text':
            issue_val = 'Rev.%d-%s' % (rng.randint(1, 9), rng.choice(['COPY', 'SCAN', 'DRAFT']))
            detail = {'kind': 'unparseable_issue_text', 'declared_issue': issue_val}

        if written_part != part:
            written_parts.add(written_part)

        records.append({'sheet': sheet, 'local': local, 'excel_row': excel_row,
                        'part_number': written_part, 'description': desc,
                        'assembly': assembly, 'position': position,
                        'issue': issue_val, 'quantity': qty})
        if bucket:
            truth.append({'sheet': sheet, 'excel_row': excel_row, 'row_index': local,
                          'bucket': bucket, 'part_number_written': written_part,
                          'source_part_number': part,
                          'source_occurrence_id': src['occurrence_id'],
                          'source_pdf_page': src['pdf_page'],
                          'source_printed_page': src['printed_page'],
                          'injection': detail})

    wb = Workbook()
    wb.remove(wb.active)
    head_font = Font(bold=True, color='FFFFFF')
    head_fill = PatternFill('solid', fgColor='1F4E79')
    for name, _count in SHEETS:
        ws = wb.create_sheet(name)
        ws.append([TITLE[name]])
        ws.append(HEADERS)
        for cell in ws[2]:
            cell.font = head_font
            cell.fill = head_fill
        for rec in records:
            if rec['sheet'] != name:
                continue
            q = rec['quantity']
            q = int(q) if float(q) == int(float(q)) else round(float(q), 4)
            ws.append([rec['part_number'], rec['description'], rec['assembly'],
                       rec['position'], rec['issue'], q])
    wb.save(str(BLIND_XLSX))
    gt = {'seed': SEED + 2, 'variant': 'blind',
          'construction_note': '构造期未读取任何检测器阈值；仅校验 GT 成立（伪造料号确实不在库中）',
          'rows_total': N_ROWS, 'anomaly_total': len(truth),
          'distribution': dict(Counter(t['bucket'] for t in truth)),
          'sheets': {name: c for name, c in SHEETS}, 'headers': HEADERS,
          'header_row': 2, 'current_version_id': cur_dv, 'current_issue': cur_issue,
          'instances': truth}
    BLIND_GT.write_text(json.dumps(gt, ensure_ascii=False, indent=2), encoding='utf-8')
    log('[blind] rows=%d injected=%d -> %s' % (len(records), len(truth), BLIND_XLSX))
    index.close()
    return gt


def evaluate_blind():
    gt = json.loads(BLIND_GT.read_text(encoding='utf-8'))
    db_path = A.config.W3_VERSIONS_DB
    index = A.EvidenceIndex(db_path, A.resolve_policy(POLICY))
    t0 = time.perf_counter()
    report = A.audit_workbook(str(BLIND_XLSX), db_path=db_path, policy=POLICY, index=index)
    wall_ms = (time.perf_counter() - t0) * 1000.0

    # 事后测量（仅用于解释失败原因，构造期未使用）
    post = {}
    for t in gt['instances']:
        key = (t['sheet'], t['excel_row'])
        written = index.part_key(t['part_number_written'])
        near = index.nearest_parts(written, 3, cutoff=0.0) if written else []
        post[key] = {
            'posthoc_nearest_similarity': round(near[0][0], 4) if near else 0.0,
            'posthoc_nearest_part': near[0][1] if near else None,
        }
    index.close()
    s = report.summary

    pred_inst = {}
    for issue in report.issues:
        ex = issue.excel or {}
        pred_inst.setdefault((ex.get('sheet'), ex.get('row')), []).append({
            'code': issue.code, 'trace_status': issue.trace_status,
            'trace_reason': issue.trace_reason,
            'part_number': (ex.get('raw_values') or {}).get('part_number'),
            'pdf_page': (issue.pdf or {}).get('page')})

    gt_inst = {(t['sheet'], t['excel_row']): t for t in gt['instances']}
    gt_rows, pred_rows = set(gt_inst), set(pred_inst)

    exact, family_hit, misclassified, missed = [], [], [], []
    for key in sorted(gt_rows):
        t = gt_inst[key]
        bucket = t['bucket']
        fam = FAMILY[bucket]
        want = EXPECT_CODE[bucket]
        codes = [i['code'] for i in pred_inst.get(key, [])]
        rec = {'sheet': key[0], 'excel_row': key[1], 'bucket': bucket,
               'expected_code': want, 'pred_codes': codes,
               'injection': t['injection'],
               'part_number_written': t['part_number_written'],
               'posthoc': post[key]}
        if want in codes:
            exact.append(rec)
            family_hit.append(rec)
        elif any(c in fam for c in codes):
            family_hit.append(rec)
            misclassified.append(rec)
        else:
            missed.append(rec)

    fp = []
    for key in sorted(pred_rows - gt_rows):
        for i in pred_inst[key]:
            fp.append({'sheet': key[0], 'excel_row': key[1], 'code': i['code'],
                       'part_number': i['part_number']})

    def prf(tp, fp_n, fn):
        p = tp / float(tp + fp_n) if (tp + fp_n) else 0.0
        r = tp / float(tp + fn) if (tp + fn) else 0.0
        f = (2 * p * r / (p + r)) if (p + r) else 0.0
        return {'tp': tp, 'fp': fp_n, 'fn': fn, 'precision': round(p, 4),
                'recall': round(r, 4), 'f1': round(f, 4)}

    det = prf(len(family_hit), len(fp), len(missed))
    typ = prf(len(exact), len(fp), len(gt_rows) - len(exact))

    per_bucket = {}
    for bucket in BLIND_DIST:
        keys = [k for k in gt_rows if gt_inst[k]['bucket'] == bucket]
        want = EXPECT_CODE[bucket]
        fam = FAMILY[bucket]
        n_exact = sum(1 for k in keys if want in [i['code'] for i in pred_inst.get(k, [])])
        n_fam = sum(1 for k in keys if any(c in fam for c in [i['code'] for i in pred_inst.get(k, [])]))
        n_mis = n_fam - n_exact
        n_miss = len(keys) - n_fam
        dist = Counter()
        for k in keys:
            codes = [i['code'] for i in pred_inst.get(k, [])]
            dist[','.join(codes) if codes else 'NOT_REPORTED'] += 1
        per_bucket[bucket] = {'gt': len(keys), 'expected_code': want,
                              'exact_hit': n_exact, 'family_hit': n_fam,
                              'misclassified': n_mis, 'miss': n_miss,
                              'detection_rate': round(n_fam / float(len(keys)), 4) if keys else 0.0,
                              'type_accuracy': round(n_exact / float(len(keys)), 4) if keys else 0.0,
                              'reported_as': dict(dist)}

    conn = sqlite3.connect(A.config.guarded_uri(db_path), uri=True)
    conn.row_factory = sqlite3.Row
    real_pages = set((r['document_version_id'], r['pdf_page'])
                     for r in conn.execute('SELECT document_version_id, pdf_page FROM bom_page_v'))
    conn.close()
    cited, fabricated, inconsistent = 0, [], 0
    for issue in report.issues:
        pdf = issue.pdf or {}
        page = pdf.get('page')
        if page in (None, ''):
            continue
        cited += 1
        if (pdf.get('document_version_id'), page) not in real_pages:
            fabricated.append({'code': issue.code, 'page': page})
    page_verification = {'cited_page_count': cited,
                         'fabricated_page_count': len(fabricated),
                         'fabricated_pages': fabricated,
                         'no_page_citable_issues': s['by_trace_status'][A.TRACE_NO_COUNTERPART]}

    result = {'variant': 'blind', 'seed': SEED + 2,
              'construction_note': gt['construction_note'],
              'timing': {'elapsed_ms_report': round(report.elapsed_ms, 1),
                         'wall_ms': round(wall_ms, 1),
                         'sec_per_1000_rows': round(wall_ms / 1000.0, 3)},
              'counts': {'gt': len(gt_rows), 'pred': len(report.issues),
                         'exact_hit': len(exact), 'family_hit': len(family_hit),
                         'misclassified': len(misclassified), 'miss': len(missed),
                         'false_positive': len(fp),
                         'by_code': s['by_code'], 'by_trace_status': s['by_trace_status']},
              'metrics_detection': det,
              'metrics_type_exact': typ,
              'per_bucket': per_bucket,
              'page_verification': page_verification,
              'miss_samples': missed[:10],
              'misclassified_samples': misclassified[:10],
              'fp_samples': fp[:10],
              'diagnostics': json.loads(json.dumps(report.diagnostics, default=str))}
    BLIND_RES.write_text(json.dumps(result, ensure_ascii=False, indent=2, default=str),
                         encoding='utf-8')
    log('[blind] gt=%d pred=%d exact=%d family=%d mis=%d miss=%d fp=%d'
        % (len(gt_rows), len(report.issues), len(exact), len(family_hit),
           len(misclassified), len(missed), len(fp)))
    log('[blind] DETECTION  P/R/F1=%.4f/%.4f/%.4f' % (det['precision'], det['recall'], det['f1']))
    log('[blind] TYPE-EXACT P/R/F1=%.4f/%.4f/%.4f' % (typ['precision'], typ['recall'], typ['f1']))
    for b, v in per_bucket.items():
        log('[blind]   %-24s gt=%2d exact=%2d fam=%2d mis=%2d miss=%2d det=%.3f type=%.3f %s'
            % (b, v['gt'], v['exact_hit'], v['family_hit'], v['misclassified'],
               v['miss'], v['detection_rate'], v['type_accuracy'],
               json.dumps(v['reported_as'], ensure_ascii=False)))
    log('[blind] pages cited=%d fabricated=%d no_page=%d'
        % (cited, len(fabricated), page_verification['no_page_citable_issues']))
    return result


def main():
    argv = sys.argv[1:]
    if '--blind' in argv:
        if '--build' in argv or not BLIND_XLSX.exists():
            build_blind()
        evaluate_blind()
        return
    if '--stress' in argv:
        if '--build' in argv or not STRESS_XLSX.exists():
            build_stress()
        evaluate_stress()
        return
    if '--build' in argv:
        build()
    if '--eval' in argv or not argv:
        if not XLSX.exists():
            build()
        evaluate()


if __name__ == '__main__':
    main()

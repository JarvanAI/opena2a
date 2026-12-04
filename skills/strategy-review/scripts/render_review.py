"""Render the grouped Human strategy table from local strategy JSON files."""

import argparse
import json
from pathlib import Path


def _route_key(row):
    return row['role'], row['task_kind'], row['specialty']


def _choices(row):
    if row is None:
        return ()
    return tuple(
        f"{candidate['agent']} {candidate['model']} {candidate['effort'] or '—'} @{candidate['account']}"
        for candidate in [row['primary'], *row['fallbacks'][:3]] if candidate is not None
    )


def _scope(role, tasks, specialty):
    suffix = f' +{specialty}' if specialty else ''
    return f'{role} [{", ".join(sorted(tasks))}]{suffix}'


def _ranked(choices):
    return ' / '.join(f'`{choice}`' for choice in choices) or '—'


def _quota_lines(context):
    lines = ['', '**额度预测与月度容量**', '']
    for row in context['forecasts'][:5]:
        reset = f" · 重置 {row['resets_at']}" if row['resets_at'] else ''
        rate = f" · {row['rate_per_hour']:.1f} 点/小时" if row['rate_per_hour'] is not None else ''
        exhausts = f" · 预计耗尽 {row['exhausts_at']}" if row['forecast_status'] == 'exhausts_before_reset' else ''
        unused = f" · 重置时剩余 {row['unused_at_reset']:.1f}%" if row['unused_at_reset'] is not None else ''
        lines.append(f"- `{row['agent']} @{row['account']} {row['pool']}/{row['period']}` "
                     f"· 已用 {row['used_percent']:.1f}% · {row['forecast_status']}{reset}{rate}{exhausts}{unused}"
                     f" · 可用重置信用 {row['valid_reset_credits']}")
    for row in context['monthly_capacity'][:5]:
        scope = f"@{row['account']} {row['pool']}/{row['period']}"
        if row['estimated_tasks_per_window'] is None:
            lines.append(f"- {row['month']} `{scope}` · 容量样本不足 · 最高已用 {row['max_used_percent']:.1f}%")
            continue
        effort = f"/{row['effort']}" if row['effort'] else ''
        change = (f" · {row['capacity_change_percent']:+.1f}% ({row['drift']})"
                  if row['capacity_change_percent'] is not None else '')
        lines.append(f"- {row['month']} `{scope} {row['model']}{effort}` "
                     f"· 约 {row['estimated_tasks_per_window']:.1f} 任务/窗口"
                     f" · {row['sample_count']} 样本{change}")
    return lines


def render(snapshot, diff=None):
    current = {_route_key(row): row for row in snapshot['routes']}
    comparisons = {_route_key(row): row for row in diff['comparisons']} if diff else {}
    grouped = {}
    for key in sorted(current.keys() | comparisons.keys(), key=lambda item: (item[0], item[1], item[2] or '')):
        role, task, specialty = key
        row = current.get(key, {})
        change = comparisons.get(key, {})
        old = _choices(change.get('before'))
        new = _choices(change.get('after', row or None))
        group = grouped.setdefault((role, specialty, old, new), {'tasks': [], 'rules': set(), 'confirm': set()})
        group['tasks'].append(task)
        group['rules'].update(row.get('rules', [reason['rule'] for reason in row.get('primary_reasons', [])]))
        group['confirm'].update(change.get('confirm_rules', []))

    lines = ['| 组合 | 基线 | 当前 |', '|---|---|---|']
    for (role, specialty, old, new), group in grouped.items():
        scope = _scope(role, group['tasks'], specialty)
        lines.append(f'| `{scope}` | {_ranked(old)} | {_ranked(new)} |')

    lines.extend(('', '**规则依据与核对**', ''))
    metadata = snapshot.get('rule_metadata', {})
    for (role, specialty, _, _), group in grouped.items():
        ids = sorted(group['rules'] | group['confirm'])
        descriptions = []
        for rule in ids:
            meta = metadata.get(rule, {})
            basis = f" · {meta['basis']}" if meta.get('basis') else ''
            protection = ' · 受保护' if meta.get('confirm_with_human') or rule in group['confirm'] else ''
            descriptions.append(f'`{rule}`{basis}{protection}')
        scope = _scope(role, group['tasks'], specialty)
        marked = ' · 需要 Human 核对' if group['confirm'] else ''
        evidence = ' · ' + '；'.join(descriptions) if descriptions else ''
        lines.append(f'- `{scope}`{marked}{evidence}')

    report = snapshot.get('expectations') or {}
    failed = [entry for entry in report.get('results', []) if entry['status'] == 'fail']
    advisory = [entry for entry in report.get('results', []) if entry['status'] == 'warn']
    lines.extend(('', '**违反的期望**', ''))
    if failed:
        for entry in failed:
            affected = '、'.join(_scope(row['role'], [row['task_kind']], row['specialty']) for row in entry['routes'])
            lines.append(f"- `{entry['id']}` · {entry['origin']} · {affected}")
    else:
        lines.append('当前快照没有违反项。' if report.get('configured') else '当前快照未记录已配置的期望。')
    for entry in advisory:
        if entry.get('kind') == 'dispatch_recorded':
            lines.append(f"- `{entry['id']}` · 仅观测 · 未记录派活 {entry.get('unrecorded', 0)} 次（不阻塞基线确认）")

    gaps = []
    if not (snapshot.get('a2aops_model') and 'R-a2aops-route' in metadata):
        gaps.append('- a2aops 尚缺少可核对的路由规则。')
    coverage = snapshot.get('backup_coverage', [])
    for row in coverage:
        if not row['primary'] and not row['backup_configured']:
            gaps.append(f"- rootorc 的 `{row['agent']} {row['model']}` 缺少符合条件的备选账号配置。")
    if not coverage:
        gaps.append('- 当前快照未记录 rootorc 接管覆盖。')
    lines.extend(('', '**规则缺口**', ''))
    lines.extend(gaps or ['当前快照没有规则缺口。'])
    if context := snapshot.get('quota_context'):
        lines.extend(_quota_lines(context))
    return '\n'.join(lines) + '\n'


def main():
    parser = argparse.ArgumentParser(description='Group strategy results by role, specialty and shortlist.')
    parser.add_argument('snapshot', type=Path)
    parser.add_argument('--diff', type=Path)
    args = parser.parse_args()
    snapshot = json.loads(args.snapshot.read_bytes())
    diff = json.loads(args.diff.read_bytes()) if args.diff else None
    print(render(snapshot, diff), end='')


if __name__ == '__main__':
    main()

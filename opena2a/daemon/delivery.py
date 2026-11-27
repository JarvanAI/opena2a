"""Advance the receipt-driven delivery ladder through narrowly scoped adapters."""

import base64
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import date, timedelta
import hmac
import http.client
import json
import logging
import os
from pathlib import Path
import re
import tempfile
import time
from urllib.parse import urlsplit
from uuid import NAMESPACE_OID, uuid4, uuid5

from ..ops.agy_draft_input import AGY_PROMPTS, composer_frame
from ..paths import read_secret
from ..platform_compat import fchmod_private, is_linux, is_macos, open_nofollow, private_exact_mode_ok
from ..quota.accounts import is_account_id
from ..quota.model import PERIODS, POOLS, valid_percent
from ..redact import redact_lines
from ..runner import ORCA_MAIL_REJECTIONS, CommandError, run_command
from ..timeutil import format_utc, utc_now
from .orca import (
    RuntimeReader, _activity, _endpoint, _identifier, _object, _registry_owners, _same_endpoint, _wait,
    match_screen, read_directory, session_reference,
)

_RECEIPT = re.compile(r'receipt_[a-f0-9]{32}')
_EVENT = re.compile(r'evt_[a-f0-9]{32}')
_CODE = re.compile(r'[a-z][a-z0-9_]{0,63}')
_NONCE = re.compile(r'[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}')
_RECIPIENT_KEY = re.compile(r'[a-f0-9]{64}')
_TITLE = 'OpenA2A runtime alert'
_SENDER_TITLE = 'opena2a-daemon'
_SENDER_STATES = ('orca_sender_missing', 'orca_sender_stale', 'orca_sender_rejected')
_MAIL_STATES = ('accepted', 'unknown', 'unreachable', *_SENDER_STATES)
_NUDGE_STATES = ('accepted', 'unknown', 'unsafe', 'unreachable', 'unsupported')
_READY_PROMPTS = {'codex': {'›', '› Ask Codex', '› Explain this codebase'},
                  'claude': {'❯'}, 'antigravity': AGY_PROMPTS}
_STAGES = ('alert', 'escalation', 'resolution')
FEISHU_FAILED = 'human_channel_feishu_failed'
_FEISHU_RECIPIENT = 'human:feishu'
_HUMAN_RECORDED = ('recorded', 'desktop_unavailable', FEISHU_FAILED)
DEFAULT_FEISHU_MUTED_CODES = frozenset({
    'idle',
    'start_unconfirmed',
    'unused_quota_at_reset',
    'catalog_unmapped',
    'catalog_slug_missing',
})
_FEISHU_EVENT_COPY = {
    'reset_card_available': (
        '提醒｜可用重置卡',
        '{target} 额度告急，检测到还有可用重置卡；如需继续使用请手动触发重置卡。',
    ),
    'confirmation_wait': (
        '提醒｜等待人工确认',
        '{target} 正停留在交互确认提示，需要你确认后才能继续。',
    ),
    'stalled': (
        '告警｜任务疑似卡死',
        '{target} 长时间无进展且对应 rootorc 未及时处理，请核查终端状态。',
    ),
    'ended_without_report': (
        '告警｜任务异常退出',
        '{target} 未汇报完工即已退出，请检查是否失败或需重试。',
    ),
    'tab_missing': (
        '告警｜终端标签消失',
        '{target} 对应的终端标签已丢失，请确认会话是否意外关闭。',
    ),
    'quota_limit': (
        '提醒｜账号触及限额',
        '{target} 已触及配额上限，请确认是否切换账号或等待重置。',
    ),
    'agy_unauthorized': (
        '告警｜Antigravity 登录失效',
        '{target} 出现 401 未授权错误，需要人工重新登录或切号。',
    ),
    'agy_eligibility_failed': (
        '告警｜Antigravity 资格校验失败',
        '{target} 账号资格校验异常，请检查账号状态。',
    ),
    'authentication_failed': (
        '告警｜账号鉴权失败',
        '{target} 登录凭据失效，需要人工重新认证。',
    ),
    'claude_quota_stale': (
        '提醒｜Claude 额度数据陈旧',
        '{target} 长时间未刷新到有效额度数据，请检查本机采集状态。',
    ),
    'rootorc_backup_threshold': (
        '提醒｜rootorc 接近配额阈值',
        '{target} 即将耗尽配额，建议确认或启动 rootorc 备份计划。',
    ),
    'rootorc_backup_ready': (
        '提醒｜rootorc 备份已就绪',
        '{target} 备份终端已就绪，待耗尽或批准后可无缝接管。',
    ),
    'rootorc_backup_review': (
        '提醒｜rootorc 备份待人工核对',
        '{target} 备份计划需要你核对并确认路由方案。',
    ),
    'rootorc_handoff_missing': (
        '告警｜缺少 rootorc 交接信封',
        '{target} 尚未登记交接信封，请及时生成以防耗尽中断。',
    ),
    'rootorc_takeover_due': (
        '告警｜rootorc 需要接管',
        '{target} 已达接管条件，请确认备份会话接管进度。',
    ),
    'rootorc_takeover_review': (
        '提醒｜rootorc 接管待人工确认',
        '{target} 接管流程需要你核对确认。',
    ),
    'rootorc_takeover_complete': (
        '通知｜rootorc 接管完成',
        '{target} 已完成新旧会话接管。',
    ),
    'daemon_code_stale': (
        '提醒｜服务代码已更新',
        '检测到本地 OpenA2A 代码已更新，请重启 opena2a 守护进程使新版本生效。',
    ),
    'idle': (
        '提醒｜任务空闲超时',
        '{target} 已空闲超时且尚未汇报完工。',
    ),
    'start_unconfirmed': (
        '提醒｜任务启动未确认',
        '{target} 派发后超时未确认开始执行。',
    ),
    'unused_quota_at_reset': (
        '提醒｜重置前存在闲置额度',
        '{target} 临近重置仍有较多未使用额度。',
    ),
    'catalog_unmapped': (
        '提醒｜模型目录存在未映射项',
        '检测到模型目录存在未映射条目，请抽空核对。',
    ),
    'catalog_slug_missing': (
        '提醒｜模型目录缺少 Slug',
        '检测到模型目录缺少匹配条目，请抽空核对。',
    ),
}
_FEISHU_DISPOSITION_LABELS = {
    'verified': '已确认解决',
    'recovered': '已自动恢复',
    'no_action_required': '无需处理',
    'manual_review': '需要人工核对',
    'insufficient_evidence': '证据不足待核查',
    'unsupported_version': '工具版本不在支持范围',
    'operation_failed': '自动处置失败',
    'human_required': '需要人工介入',
    'outcome_unknown': '处置结果未知',
}
_FEISHU_REF_LABELS = (
    ('task_title', '任务'),
    ('dispatch_id', '派发'),
    ('task_id', '工单'),
    ('terminal_handle', '终端'),
)


def _format_feishu_event(event, scope_label, references, receipt, disposition=None):
    target = '本机服务' if scope_label == '<local>' else ('当前会话' if scope_label == '<session>' else f'账号 {scope_label}')
    title, template = _FEISHU_EVENT_COPY.get(
        event.code,
        (f'提醒｜{event.code}', '{target} 触发事件 {code}，请查看详情。'),
    )
    lines = [
        f'【OpenA2A {title}】',
        template.format(target=target, code=event.code),
    ]
    if disposition:
        label = _FEISHU_DISPOSITION_LABELS.get(disposition, disposition)
        prefix = '处理结果' if event.delivery_stage == 'resolution' else '升级原因'
        lines.append(f'{prefix}：{label}（{disposition}）')
    for key, label in _FEISHU_REF_LABELS:
        value = references.get(key)
        if value:
            lines.append(f'{label}：{value}')
    lines.append(f'回执：{receipt}')
    return '\n'.join(lines)


@dataclass(frozen=True)
class DeliveryResult:
    codes: tuple[str, ...] = ()


@dataclass(frozen=True)
class AckResult:
    status: str
    at: str | None = None


def _valid(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def ack_delivery(conn, receipt_id, *, now) -> AckResult:
    if not _valid(_RECEIPT, receipt_id):
        return AckResult('unknown_receipt')
    now = format_utc(now)
    with conn:
        conn.execute('UPDATE daemon_deliveries SET ack_at = coalesce(ack_at, ?) WHERE receipt_id = ?',
                     (now, receipt_id))
        row = conn.execute('SELECT ack_at FROM daemon_deliveries WHERE receipt_id = ?', (receipt_id,)).fetchone()
    return AckResult('acknowledged', row['ack_at']) if row else AckResult('unknown_receipt')


def _open_event(conn, event):
    stage = event.delivery_stage
    if stage not in _STAGES:
        return None
    if stage == 'alert':
        return conn.execute("""
            SELECT human_at FROM daemon_events
            WHERE id = ? AND closed_at IS NULL AND resolved_at IS NULL
        """, (event.id,)).fetchone()
    return conn.execute(f"""
        SELECT {stage}_human_at AS human_at FROM daemon_events
        WHERE id = ? AND {stage}_code = ? AND {stage}_delivered_at IS NULL
    """, (event.id, event.disposition_code)).fetchone()


def _delivery(conn, event, key):
    return conn.execute('SELECT * FROM daemon_deliveries WHERE event_id = ? AND stage = ? AND recipient_key = ?',
                        (event.id, event.delivery_stage, key)).fetchone()


def _claim(conn, event, key, stage, now):
    column = {'mail': 'mail_at', 'nudge': 'nudge_at'}[stage]
    conn.execute('BEGIN IMMEDIATE')
    with conn:
        if _open_event(conn, event) is None:
            return False
        return bool(conn.execute(f"""
            UPDATE daemon_deliveries SET {column} = ?
            WHERE event_id = ? AND stage = ? AND recipient_key = ?
                AND ack_at IS NULL AND human_at IS NULL AND {column} IS NULL
        """, (now, event.id, event.delivery_stage, key)).rowcount)


def _record(conn, event, key, stage, status):
    column = {'mail': 'mail_status', 'nudge': 'nudge_status'}[stage]
    with conn:
        conn.execute(f"""
            UPDATE daemon_deliveries SET {column} = ? WHERE event_id = ? AND stage = ? AND recipient_key = ?
        """, (status, event.id, event.delivery_stage, key))


def _human(conn, event, transport, now, key=None):
    current = _open_event(conn, event)
    if current is None:
        return 'event_closed'
    if key is not None:
        row = _delivery(conn, event, key)
        if row is None or row['ack_at'] is not None:
            return 'acknowledged'
    result = 'recorded' if current['human_at'] else transport.notify_human(event, now, conn=conn)
    if result in _HUMAN_RECORDED:
        stage = event.delivery_stage
        column = 'human_at' if stage == 'alert' else f'{stage}_human_at'
        with conn:
            conn.execute(f'UPDATE daemon_events SET {column} = coalesce({column}, ?) WHERE id = ?', (now, event.id))
            conn.execute("""
                UPDATE daemon_deliveries SET human_at = coalesce(human_at, ?)
                WHERE event_id = ? AND stage = ? AND recipient_key IN (?, ?) AND ack_at IS NULL
            """, (now, event.id, stage, key, _FEISHU_RECIPIENT))
    return result if result in _HUMAN_RECORDED else 'write_failed'


def _elapsed(now, then, timeout):
    return utc_now(now) - utc_now(then) > timedelta(minutes=timeout)


def advance_delivery(conn, event, recipients, *, now, transport, dry_run=False, notify_only=False,
                     disposition_recipients=None) -> DeliveryResult:
    now = format_utc(now)
    recipients = tuple(dict.fromkeys(r for r in recipients if _valid(_RECIPIENT_KEY, r.key)))
    codes = list(_advance_stage(conn, event, recipients, now, transport, dry_run, notify_only).codes)
    if dry_run:
        return DeliveryResult(tuple(codes))
    if disposition_recipients is not None:
        recipients = tuple(dict.fromkeys(r for r in disposition_recipients if _valid(_RECIPIENT_KEY, r.key)))
    row = conn.execute("""
        SELECT escalation_code, resolution_code, resolution_excluded_recipient, human_at
        FROM daemon_events WHERE id = ?
    """, (event.id,)).fetchone()
    if row is not None:
        for stage in _STAGES[1:]:
            code = row[f'{stage}_code']
            if code is None:
                continue
            notice = replace(event, delivery_stage=stage, disposition_code=code)
            excluded = row['resolution_excluded_recipient'] if stage == 'resolution' else None
            targets = tuple(r for r in recipients if r.key != excluded)
            human_due = stage == 'resolution' and (row['human_at'] is not None
                                                   or notify_only and notice.severity == 'human')
            # A resolution addressed only to the resolver needs no fallback.
            skip_empty = excluded is not None and not targets and not human_due and not conn.execute("""
                SELECT 1 FROM daemon_deliveries WHERE event_id = ? AND stage = 'resolution'
            """, (event.id,)).fetchone()
            if not skip_empty:
                codes.extend(_advance_stage(conn, notice, targets, now, transport, False, notify_only,
                                            human_due=human_due).codes)
            _complete_stage(conn, notice, now, human_due=human_due, skip_empty=skip_empty)
    return DeliveryResult(tuple(codes))


def _complete_stage(conn, event, now, *, human_due, skip_empty):
    stage = event.delivery_stage
    with conn:
        conn.execute(f"""
            UPDATE daemon_events SET {stage}_delivered_at = ?
            WHERE id = ? AND {stage}_delivered_at IS NULL
                AND (NOT ? OR {stage}_human_at IS NOT NULL)
                AND (? OR {stage}_human_at IS NOT NULL OR EXISTS (
                    SELECT 1 FROM daemon_deliveries WHERE event_id = daemon_events.id AND stage = ?
                ))
                AND NOT EXISTS (
                    SELECT 1 FROM daemon_deliveries WHERE event_id = daemon_events.id AND stage = ?
                        AND ack_at IS NULL AND human_at IS NULL
                )
        """, (now, event.id, human_due, skip_empty, stage, stage))


def _advance_stage(conn, event, recipients, now, transport, dry_run, notify_only, *, human_due=False):
    current = _open_event(conn, event)
    if current is None or (event.severity == 'automatic' and event.delivery_stage == 'alert'):
        return DeliveryResult()
    human_now = human_due or (notify_only and (
        event.severity == 'human' or event.disposition_code == 'human_required'
    ))
    if not recipients and event.scope == 'session' and event.owner is None and not human_now:
        return DeliveryResult(('owner_unknown',))
    if dry_run:
        return DeliveryResult(('simulated_mail',) * len(recipients) or (
            'simulated_human' if transport.targets_known else 'target_unknown',
        ))
    codes = []
    if human_now and not current['human_at']:
        codes.append(_human(conn, event, transport, now))
        current = _open_event(conn, event)
        if current is None:
            return DeliveryResult(tuple(codes))
    if not recipients and not transport.targets_known:
        return DeliveryResult(tuple(codes) or ('target_unknown',))
    if event.delivery_stage != 'alert' and transport.targets_known:
        seen = {r.key for r in recipients}
        for row in conn.execute("""
            SELECT recipient_key FROM daemon_deliveries
            WHERE event_id = ? AND stage = ? AND ack_at IS NULL AND human_at IS NULL AND recipient_key <> ?
        """, (event.id, event.delivery_stage, _FEISHU_RECIPIENT)).fetchall():
            if row['recipient_key'] not in seen:
                codes.append(_human(conn, event, transport, now, row['recipient_key']))
    if not recipients:
        if not codes and not current['human_at']:
            codes.append(_human(conn, event, transport, now))
        return DeliveryResult(tuple(codes))

    wait_minutes = getattr(transport, 'wait_minutes', 15)
    conn.execute('BEGIN IMMEDIATE')
    with conn:
        if _open_event(conn, event) is None:
            return DeliveryResult()
        conn.executemany("""
            INSERT OR IGNORE INTO daemon_deliveries(event_id, stage, recipient_key, receipt_id)
            VALUES (?, ?, ?, ?)
        """, ((event.id, event.delivery_stage, r.key, 'receipt_' + uuid4().hex) for r in recipients))
    for recipient in recipients:
        key = recipient.key
        row = _delivery(conn, event, key)
        if row is None or row['ack_at'] is not None or row['human_at'] is not None:
            continue
        receipt = row['receipt_id']
        if _claim(conn, event, key, 'mail', now):
            state = transport.send_mail(recipient, event, receipt)
            state = state if state in _MAIL_STATES else 'unknown'
            _record(conn, event, key, 'mail', state)
            codes.append(state if state in _SENDER_STATES else 'mail_' + state)
            if state in ('unreachable', 'orca_sender_rejected'):
                codes.append(_human(conn, event, transport, now, key))
            if state != 'orca_sender_missing':
                continue

        row = _delivery(conn, event, key)
        if row is None or row['ack_at'] is not None or row['human_at'] is not None:
            continue
        if row['mail_status'] in ('unreachable', 'orca_sender_rejected'):
            codes.append(_human(conn, event, transport, now, key))
            continue
        if row['mail_status'] != 'orca_sender_missing' and not _elapsed(now, row['mail_at'], wait_minutes):
            continue
        if notify_only:
            codes.append(_human(conn, event, transport, now, key))
            continue
        if row['mail_status'] in (None, 'unknown') and transport.status(recipient, event, receipt) == 'accepted':
            _record(conn, event, key, 'mail', 'accepted')
        if _claim(conn, event, key, 'nudge', now):
            state = transport.send_nudge(recipient, event, receipt)
            state = state if state in _NUDGE_STATES else 'unknown'
            _record(conn, event, key, 'nudge', state)
            codes.append('nudge_' + state)
            if state in ('unsafe', 'unreachable', 'unsupported'):
                codes.append(_human(conn, event, transport, now, key))
            continue
        row = _delivery(conn, event, key)
        if row['ack_at'] is not None or row['human_at'] is not None:
            continue
        if row['nudge_at'] and (row['nudge_status'] in ('unsafe', 'unreachable', 'unsupported')
                                or _elapsed(now, row['nudge_at'], wait_minutes)):
            codes.append(_human(conn, event, transport, now, key))
    return DeliveryResult(tuple(codes))


def atomic_private_text(path: Path, content: str) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    staging = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as handle:
            staging = Path(handle.name)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(staging, path)
    finally:
        if staging is not None:
            staging.unlink(missing_ok=True)


def _post_feishu(message):
    try:
        url = urlsplit(read_secret('FEISHU_WEBHOOK_URL', file_only=True) or '')
        if url.scheme != 'https' or not url.hostname or url.username is not None or url.fragment:
            raise ValueError
        payload = {'msg_type': 'text', 'content': {'text': message}}
        secret = read_secret('FEISHU_SECRET', file_only=True)
        if secret:
            timestamp = str(int(time.time()))
            # Feishu signs an empty message using timestamp + LF + secret as the HMAC key.
            key = f'{timestamp}\n{secret}'.encode('utf-8')
            payload.update(timestamp=timestamp, sign=base64.b64encode(hmac.digest(key, b'', 'sha256')).decode('ascii'))
        target = url.path or '/'
        if url.query:
            target += '?' + url.query
        with closing(http.client.HTTPSConnection(url.hostname, url.port, timeout=5)) as connection:
            connection.request('POST', target, json.dumps(payload).encode('utf-8'),
                               headers={'Content-Type': 'application/json'})
            with closing(connection.getresponse()) as response:
                if 200 <= response.status < 300:
                    result = json.loads(response.read(64 * 1024))
                    code = result.get('code', result.get('StatusCode')) if isinstance(result, dict) else None
                    if type(code) is int and code == 0:
                        return True
    except (OSError, ValueError, http.client.HTTPException, RecursionError):
        pass
    return False


def _send_feishu_cli(message, receipt, runner):
    try:
        recipient = read_secret('FEISHU_USER_OPEN_ID', file_only=True)
        if not recipient:
            return False
        result = json.loads(runner([
            'lark-cli', 'im', '+messages-send', '--as', 'bot', '--user-id', recipient,
            '--text', message, '--idempotency-key', receipt,
        ], timeout=60))
    except (CommandError, OSError, ValueError, RecursionError):
        return False
    if not isinstance(result, dict) or result.get('ok') is not True:
        return False
    data = result.get('data')
    message_id = data.get('message_id') if isinstance(data, dict) else None
    return isinstance(message_id, str) and bool(message_id.strip())


class HumanChannel:
    def __init__(self, root, *, mode='auto', transport='webhook', env=None, runner=run_command,
                 muted_codes=DEFAULT_FEISHU_MUTED_CODES):
        self.path = Path(root) / 'human-alerts.jsonl'
        self.mode = mode
        self.transport = transport
        self.env = os.environ if env is None else env
        self.runner = runner
        self.muted_codes = frozenset(muted_codes) if muted_codes is not None else DEFAULT_FEISHU_MUTED_CODES

    def _send_feishu(self, message, receipt):
        delivered = (
            _send_feishu_cli(message, receipt, self.runner) if self.transport == 'lark-cli' else _post_feishu(message)
        )
        if not delivered:
            logging.getLogger(__name__).warning(FEISHU_FAILED)
        return delivered

    def notify(self, event, now, *, receipt=None):
        if not _valid(_EVENT, event.id) or not _valid(_CODE, event.code):
            return 'write_failed'
        record = {'event_id': event.id, 'code': event.code, 'at': format_utc(now),
                  'scope': event.scope if event.scope in ('account', 'session', 'local') else 'local'}
        if event.delivery_stage != 'alert':
            if event.delivery_stage not in _STAGES or not _valid(_CODE, event.disposition_code):
                return 'write_failed'
            record.update(stage=event.delivery_stage, disposition=event.disposition_code)
        if is_account_id(event.account):
            record['account'] = event.account
        references = session_reference(event.session_ref) if event.scope == 'session' else {}
        record.update(references)
        reference_lines = _reference_lines(references)
        if self.mode == 'feishu':
            if not _valid(_RECEIPT, receipt):
                return 'write_failed'
            command = f'opena2a daemon --ack {receipt}'
            record.update(receipt_id=receipt, ack_command=command)
            if event.code in self.muted_codes and event.disposition_code != 'human_required':
                record['suppressed_feishu'] = True
                status = self._record(record)
                return 'recorded' if status in ('recorded', 'duplicate') else 'write_failed'
            scope = record.get('account', f'<{record["scope"]}>')
            text = _format_feishu_event(event, scope, references, receipt, record.get('disposition'))
            if self._send_feishu(text, receipt):
                return 'recorded'
            return 'write_failed' if self._record(record) == 'write_failed' else FEISHU_FAILED
        message = (event.id + '\n' + reference_lines).rstrip()
        return self._publish(record, _TITLE, message)

    def summary(self, record):
        if not _valid_summary(record):
            return 'write_failed'
        message = (f'{record["automatic_completed"]} completed, {record["ongoing_failures"]} ongoing failures, '
                   f'{record["human_required"]} Human decisions')
        compliance = record.get('dispatch_compliance')
        rate = '暂不可用'
        if compliance is not None:
            recorded, total = compliance['recorded'], compliance['total']
            rate = f'{recorded / total:.1%} ({recorded}/{total})' if total else '无派活'
        line = f'\n派活记录合规率 {rate}'
        if self.mode == 'feishu':
            status = self._record(record)
            if status != 'recorded':
                return 'recorded' if status == 'duplicate' else status
            text = (
                f'【OpenA2A 每日运行日报】{record["day"]}\n'
                f'自动完成：{record["automatic_completed"]} 项｜'
                f'进行中异常：{record["ongoing_failures"]} 项｜'
                f'待你决策：{record["human_required"]} 项\n'
                f'派活记录合规率：{rate}'
            )
            receipt = 'receipt_' + uuid5(NAMESPACE_OID, f'opena2a:feishu:daily-summary:{record["day"]}').hex
            return 'recorded' if self._send_feishu(text, receipt) else FEISHU_FAILED
        return self._publish(record, 'OpenA2A daily runtime summary', message + line)

    def latest_summary(self):
        try:
            content = self.path.read_text(encoding='utf-8')
        except FileNotFoundError:
            return None
        return next((item for item in _records(reversed(content.splitlines())) if _valid_summary(item)), None)

    def strategy_notice(self, counts, trigger, now, *, mode, review=None):
        descriptions = {
            'expectations': '{} 条期望违反',
            'human_review': '{} 个组合需要 Human 核对',
        }
        labels = {'ok': '通过', 'needs_human': '建议核对', 'suspect_regression': '疑似回归'}
        if (counts.keys() - descriptions.keys()
                or any(type(count) is not int or count <= 0 for count in counts.values())):
            return 'write_failed'
        if review is not None:
            if (not isinstance(review, tuple) or len(review) != 2 or not isinstance(review[0], str)
                    or review[0] not in labels or type(review[1]) is not int or not 0 <= review[1] <= 5):
                return 'write_failed'
            verdict, findings = review
        if not counts and (review is None or verdict != 'suspect_regression'):
            return 'write_failed'
        day = utc_now(now).astimezone().date().isoformat()
        categories = sorted(counts) or ['llm_review']
        record = {'type': 'strategy_notice', 'day': day, 'at': format_utc(now),
                  'categories': categories, 'counts': counts or {'llm_review': findings}}
        if review is not None:
            record['llm_review'] = {'verdict': verdict, 'findings_count': findings}
        send = None
        if mode == 'feishu':
            detail = f'{labels[verdict]}，{findings} 项发现' if review is not None else ''
            if counts:
                text = '，'.join(descriptions[key].format(counts[key]) for key in categories)
                if review is not None:
                    text += f'（LLM 审查：{detail}）'
            else:
                text = f'LLM 审查发现{labels[verdict]}（{findings} 项发现）'
            receipt = 'receipt_' + uuid5(NAMESPACE_OID, f'opena2a:feishu:strategy:{day}:{categories}').hex

            def send():
                return self._send_feishu(f'策略有 {text}。回复“{trigger}”开始。', receipt)

        status = self._record(record, deliver=send)
        return 'recorded' if status == 'duplicate' else status

    def _record(self, record, *, deliver=None):
        try:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with open(self.path, 'a+', encoding='utf-8',
                      opener=lambda path, flags: open_nofollow(path, flags, 0o600)) as handle:
                fd = handle.fileno()
                if not private_exact_mode_ok(os.fstat(fd), 0o600):
                    fchmod_private(fd, 0o600)
                handle.seek(0)
                content = handle.read()
                key = _record_key(record)
                if any(_record_key(existing) == key for existing in _records(content.splitlines())):
                    return 'duplicate'
                if deliver is not None and not deliver():
                    return FEISHU_FAILED
                separator = '\n' if content and not content.endswith('\n') else ''
                handle.write(separator + json.dumps(record) + '\n')
                handle.flush()
                os.fsync(fd)
        except (OSError, ValueError, AttributeError, RecursionError):
            return 'write_failed'
        return 'recorded'

    def _publish(self, record, title, message):
        status = self._record(record)
        if status != 'recorded':
            return 'recorded' if status == 'duplicate' else status
        if self.mode == 'auto':
            command = None
            if is_macos():
                command = ['osascript', '-e',
                           'on run argv\n'
                           'display notification (item 2 of argv) with title (item 1 of argv)\n'
                           'end run',
                           title, message]
            elif is_linux() and (self.env.get('DISPLAY') or self.env.get('WAYLAND_DISPLAY')):
                command = ['notify-send', title, message]
            if command:
                try:
                    self.runner(command, timeout=5)
                except (CommandError, OSError):
                    return 'desktop_unavailable'
        return 'recorded'


def _records(lines):
    for line in lines:
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(row, dict):
            yield row


def _record_key(record):
    if record.get('type') == 'daily_summary':
        return ('daily_summary', record.get('day'))
    if record.get('type') == 'strategy_notice':
        return ('strategy_notice', record.get('day'), record.get('categories'))
    return ('alert', record.get('event_id'), record.get('stage', 'alert'))


def _valid_summary(record):
    counts = ('automatic_completed', 'ongoing_failures', 'human_required')
    if set(record) - {'dispatch_compliance'} != {'type', 'day', 'at', *counts} or record['type'] != 'daily_summary':
        return False
    try:
        if date.fromisoformat(record['day']).isoformat() != record['day'] or format_utc(record['at']) != record['at']:
            return False
    except (ValueError, TypeError, AttributeError):
        return False
    compliance = record.get('dispatch_compliance')
    return all(type(record[key]) is int and record[key] >= 0 for key in counts) and (
        compliance is None or (isinstance(compliance, dict) and set(compliance) == {'recorded', 'total'}
        and all(type(value) is int for value in compliance.values())
        and 0 <= compliance['recorded'] <= compliance['total'])
    )


def _reference_lines(references):
    return ''.join(f'{key} {value}\n' for key, value in references.items())


def _body(event, receipt, *, detail=False):
    if not _valid(_EVENT, event.id) or not _valid(_CODE, event.code) or not _valid(_RECEIPT, receipt):
        raise CommandError('delivery_invalid')
    scope = event.account if is_account_id(event.account) else 'session' if event.scope == 'session' else 'local'
    body = f'OpenA2A {event.code} {event.id} {scope} receipt {receipt}'
    if event.delivery_stage != 'alert':
        if event.delivery_stage not in _STAGES or not _valid(_CODE, event.disposition_code):
            raise CommandError('delivery_invalid')
        body += f' {event.delivery_stage} {event.disposition_code}'
    if (detail and event.code == 'unused_quota_at_reset' and valid_percent(event.unused_points)
            and event.resets_at and event.pool in POOLS and event.period in PERIODS):
        remaining = max(0, round((utc_now(event.resets_at) - utc_now(event.last_at)).total_seconds() / 60))
        estimate = f'about {event.unused_tasks:.1f} tasks' if event.unused_tasks is not None else 'task estimate unavailable'
        body += f'. {event.pool} {event.period} resets in about {remaining} min, {event.unused_points:.1f} points forecast unused, {estimate}.'
    if detail:
        references = session_reference(event.session_ref) if event.scope == 'session' else {}
        body += f'\n{_reference_lines(references)}After reading, run opena2a daemon --ack {receipt}'
    return body


def _request_id(stage, receipt):
    return str(uuid5(NAMESPACE_OID, f'opena2a:{stage}:{receipt}'))


def ready_screen(reader, endpoint, *, require_empty=False):
    """Return the checked screen lines for a ready prompt and empty draft."""
    screen = _object(reader.query('terminal', 'read', '--terminal', endpoint.handle,
                                  '--screen', '--limit', '80').get('terminal'))
    truncated = screen.get('truncated')
    if (screen.get('handle') != endpoint.handle or screen.get('source') != 'screen'
            or screen.get('status') != 'running' or type(truncated) is not bool):
        return ()
    agy = endpoint.agent == 'antigravity'
    partial = truncated or screen.get('limited') is True
    if partial and not agy:
        return ()
    tail = screen.get('tail')
    if (not isinstance(tail, list) or len(tail) > 80 or any(not isinstance(line, str) for line in tail)
            or match_screen(endpoint.agent, tail, waiting=True)):
        return ()
    empty_drafts = ('',) if require_empty or agy else ('', None)
    if agy and (partial or 'draft' not in screen):
        if (screen.get('incarnationId', endpoint.incarnation) != endpoint.incarnation
                or composer_frame(screen).state != 'empty'):
            return ()
    elif ('draft' not in screen or screen['draft'] not in empty_drafts
          or not any(line.strip() in _READY_PROMPTS.get(endpoint.agent, ()) for line in tail[-8:])):
        return ()
    return redact_lines(tail)


class OrcaTransport:
    def __init__(self, snapshot, channel, *, runner=run_command, wait_minutes=15, budget=15):
        self.snapshot = snapshot
        self.channel = channel
        ready = snapshot.complete if snapshot.routing_ready is None else snapshot.routing_ready
        self.targets_known = ready and 'registry_unavailable' not in snapshot.codes
        self.wait_minutes = wait_minutes
        self.reader = None
        if snapshot.registry_config is not None and snapshot.runtime_id is not None:
            config = snapshot.registry_config
            self.reader = RuntimeReader(config, runner, config.secret, budget=budget)
            self.reader.runtime_id = snapshot.runtime_id

    def _verified(self, recipient):
        if not self.targets_known or self.reader is None or not recipient.mailbox.startswith('run:'):
            raise CommandError('target_unknown')
        run = recipient.mailbox[4:]
        if not _identifier(run):
            raise CommandError('target_unknown')
        reader = self.reader
        reader.fence()
        result = reader.query('orchestration', 'run-show', '--id', run, '--full')
        current = _object(result.get('run'))
        if current.get('id') != run:
            raise CommandError('target_unknown')
        config = reader.config
        endpoint = None
        if recipient.endpoint:
            handle = recipient.endpoint.handle
            if current.get('coordinator_handle') != handle:
                raise CommandError('target_unknown')
            endpoint = _endpoint(_object(reader.query('terminal', 'show', '--terminal', handle).get('terminal')))
            if not _same_endpoint(recipient.endpoint, endpoint):
                raise CommandError('target_unknown')
        directory = (read_directory(config.directory, runner=reader.run, private_binding=True)
                     if config.directory is not None else None)
        owners = _registry_owners(reader, config, directory, {run: current},
                                  {endpoint.handle: endpoint} if endpoint else {}, set())
        if run not in owners or owners[run].key != recipient.key:
            raise CommandError('target_unknown')
        return endpoint

    def _sender(self):
        result = self.reader.query('terminal', 'list', '--limit', '1000')
        rows = result.get('terminals')
        if (not isinstance(rows, list) or result.get('truncated') is not False
                or result.get('totalCount', len(rows)) != len(rows)):
            raise CommandError('orca_sender_missing')
        matches = [row for row in rows if isinstance(row, dict) and row.get('title') == _SENDER_TITLE]
        if len(matches) != 1:
            raise CommandError('orca_sender_missing')
        try:
            expected = _endpoint(matches[0])
            shown = _object(self.reader.query('terminal', 'show', '--terminal', expected.handle).get('terminal'))
            current = _endpoint(shown)
        except CommandError:
            raise CommandError('orca_sender_stale') from None
        if (not _same_endpoint(expected, current) or shown.get('title') != _SENDER_TITLE
                or not current.connected or not current.writable
                or shown.get('agentIdentity') not in (None, 'shell')):
            raise CommandError('orca_sender_stale')
        return current.handle

    def status(self, recipient, event, receipt):
        try:
            self._verified(recipient)
            result = self.reader.query('orchestration', 'inbox', '--terminal', recipient.mailbox, '--limit', '50', '--full')
            for row in result.get('messages', ()):
                if row.get('type') != 'status' or row.get('to_handle') != recipient.mailbox:
                    continue
                payload = json.loads(row.get('payload', '{}'))
                if isinstance(payload, dict) and payload.get('receiptId') == receipt and payload.get('eventId') == event.id:
                    return 'accepted'
        except (CommandError, AttributeError, ValueError, TypeError, RecursionError):
            pass
        return 'unknown'

    def send_mail(self, recipient, event, receipt):
        try:
            self._verified(recipient)
            sender = self._sender()
            result = self.reader.query(
                'orchestration', 'send', '--type', 'status', '--to', recipient.mailbox,
                '--from', sender, '--subject', _TITLE, '--body', _body(event, receipt, detail=True),
                '--payload', json.dumps({'eventId': event.id, 'receiptId': receipt}),
                '--retry-request', _request_id('mail', receipt), '--full',
            )
            message = result.get('message')
            if isinstance(message, dict) and _identifier(message.get('id')):
                return 'accepted'
        except CommandError as error:
            if error.code in _SENDER_STATES:
                return error.code
            if error.code in ORCA_MAIL_REJECTIONS:
                return 'orca_sender_rejected'
        return 'unknown'

    def send_401_continue(self, session, event, nonce):
        binding = session.binding
        if (binding is None or not session.dispatched or session.live is not True or session.waiting is not False
                or session.state not in ('idle', 'stalled') or session.agent != 'antigravity'
                or event.code != 'agy_unauthorized' or event.scope != 'session' or event.scope_key != session.key
                or not _valid(_EVENT, event.id) or not _valid(_NONCE, nonce)
                or not self.targets_known or self.reader is None):
            return 'unsafe'
        reader = self.reader
        expected = binding.endpoint
        try:
            reader.fence()
            run = _object(reader.query('orchestration', 'run-show', '--id', binding.run, '--full').get('run'))
            if (run.get('id') != binding.run or not _identifier(run.get('coordinator_handle'))
                    or run['coordinator_handle'] == expected.handle):
                return 'unsafe'
            proof = reader.query('orchestration', 'worker-show', '--dispatch', binding.dispatch, '--full')
            dispatch, observation = _object(proof.get('dispatch')), _object(proof.get('observation'))
            current = _endpoint(_object(proof.get('terminal')))
            ids = tuple(dispatch.get(field) for field in ('id', 'taskId', 'runId', 'processIncarnation', 'assigneeHandle'))
            if (ids != (binding.dispatch, binding.task, binding.run, binding.process, expected.handle)
                    or not _same_endpoint(current, expected) or current.agent != 'antigravity'
                    or not current.connected or observation.get('exactWorker') is not True
                    or _wait(observation) is not False or current.waiting is not False
                    or _activity(_object(proof.get('worker', {})).get('stage')) not in ('idle', 'stalled')):
                return 'unsafe'
            screen = _object(reader.query('terminal', 'read', '--terminal', current.handle, '--screen',
                                          '--limit', '80').get('terminal'))
            tail = screen.get('tail')
            if (screen.get('handle') != current.handle or screen.get('source') != 'screen'
                    or screen.get('status') != 'running' or screen.get('truncated') is not False
                    or screen.get('limited') is True or screen.get('draft', 'unknown') not in ('', None)
                    or not isinstance(tail, list) or len(tail) > 80 or any(not isinstance(line, str) for line in tail)
                    or match_screen('antigravity', tail, waiting=True) != ('agy_unauthorized',)):
                return 'unsafe'
            actual = _endpoint(_object(reader.query('terminal', 'show', '--terminal', current.handle).get('terminal')))
            if not _same_endpoint(current, actual) or not actual.connected or actual.waiting is not False:
                return 'unsafe'
            sender = self._sender()
            result = reader.query(
                'orchestration', 'send', '--type', 'status', '--to', 'dispatch:' + binding.dispatch,
                '--from', sender, '--subject', 'OpenA2A agy continuation', '--body', '继续',
                '--payload', json.dumps({'eventId': event.id}), '--retry-request', nonce, '--full',
            )
            message = result.get('message')
            if isinstance(message, dict) and _identifier(message.get('id')):
                return 'accepted'
        except CommandError as error:
            if error.code in _SENDER_STATES or error.code in ORCA_MAIL_REJECTIONS:
                return 'unreachable'
        return 'unknown'

    def send_nudge(self, recipient, event, receipt):
        try:
            endpoint = self._verified(recipient)
            if endpoint is None:
                return 'unreachable'
            if 'terminal.prompt-delivery.v1' not in self.reader.capabilities:
                return 'unsupported'
            if (not endpoint.connected or not endpoint.writable or endpoint.waiting is not False
                    or endpoint.agent not in _READY_PROMPTS):
                return 'unsafe'
            if not ready_screen(self.reader, endpoint):
                return 'unsafe'
            current = self._verified(recipient)
            if (current is None or not _same_endpoint(current, endpoint) or current.waiting is not False
                    or not current.connected or not current.writable or current.agent != endpoint.agent
                    or 'terminal.prompt-delivery.v1' not in self.reader.capabilities):
                return 'unsafe'
            result = self.reader.query(
                'terminal', 'send', '--terminal', endpoint.handle, '--text', _body(event, receipt),
                '--enter', '--wait-submit', '1', '--retry-request', _request_id('nudge', receipt),
            )
            send = _object(result.get('send'))
            prompt = send.get('prompt')
            if (send.get('accepted') is True and isinstance(prompt, dict) and prompt.get('provider') != 'old-host'
                    and prompt.get('processIncarnation') == endpoint.incarnation):
                return 'accepted'
        except CommandError as error:
            if error.code == 'target_unknown':
                return 'unsafe'
        return 'unknown'

    def notify_human(self, event, now, *, conn):
        if self.channel.mode != 'feishu':
            return self.channel.notify(event, now)
        with conn:
            conn.execute("""
                INSERT OR IGNORE INTO daemon_deliveries(event_id, stage, recipient_key, receipt_id)
                VALUES (?, ?, ?, ?)
            """, (event.id, event.delivery_stage, _FEISHU_RECIPIENT, 'receipt_' + uuid4().hex))
            row = _delivery(conn, event, _FEISHU_RECIPIENT)
        if row['ack_at'] is not None:
            return 'recorded'
        return self.channel.notify(event, now, receipt=row['receipt_id'])

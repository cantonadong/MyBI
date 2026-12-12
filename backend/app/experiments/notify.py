"""Experiment alerts: after each stored result, compare with the previous one and, for the events the experiment
subscribes to, write an 'alert' entry to its log and post to its webhook (generic / Slack, WeCom, Feishu, DingTalk)."""
import json
import logging
import os
import smtplib
import ssl
import urllib.request
from email.errors import HeaderParseError
from email.headerregistry import Address
from email.message import EmailMessage
from threading import Thread
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from ..db import SessionLocal
from .models import Experiment, ExperimentEvent

logger = logging.getLogger('mylab.experiments')
EVENTS = ('recommendation', 'health', 'sample', 'final', 'significant', 'guardrail', 'deadline')

TEXT = {
    'zh': {
        'deadline': '已到计划结束时间：{0}（{1}）',
        'significant': '序贯检验主指标首次显著', 'guardrail': '护栏指标未通过',
        'recommendation': '建议从“{0}”变为“{1}”', 'health': '健康检查发现严重问题：{0}', 'sample': '已达到计划样本量（{0} 个单元）',
        'final': '最终结果：{0}', 'title': '[MyLab 实验] {0}',
        'ship': '建议上线 {0}', 'no_ship': '建议不上线', 'keep_running': '继续运行', 'investigate': '数据异常，请先排查', 'no_effect': '无显著差异', 'none': '无',
        'srm': '样本比例失衡', 'no_units': '没有曝光单元', 'daily_srm': '某天开始比例失衡', 'multiple_exposure': '同一单元进入多个变体', 'pre_period_bias': '实验前已有差异',
    },
    'en': {
        'deadline': 'Scheduled end reached: {0} ({1})',
        'significant': 'First significant primary metric in sequential testing', 'guardrail': 'Guardrail failed',
        'recommendation': 'Recommendation changed from "{0}" to "{1}"', 'health': 'Health checks found critical issues: {0}', 'sample': 'Planned sample reached ({0} units)',
        'final': 'Final result: {0}', 'title': '[MyLab experiment] {0}',
        'ship': 'Ship {0}', 'no_ship': "Don't ship", 'keep_running': 'Keep running', 'investigate': 'Data issue, investigate first', 'no_effect': 'No significant difference', 'none': 'none',
        'srm': 'Sample ratio mismatch', 'no_units': 'No exposed units', 'daily_srm': 'Ratio mismatch from a certain day', 'multiple_exposure': 'Units in multiple variants', 'pre_period_bias': 'Pre-experiment difference',
    },
}


def recommendation_text(summary: dict | None, words: dict) -> str:
    if not summary:
        return words['none']
    value = summary.get('recommendation') or 'none'
    return words.get(value, value).format(summary.get('variant') or '')


def changes(kind: str, before: dict | None, analysis: dict, health: list, words: dict) -> list[tuple[str, str]]:
    found = []
    old_summary = (before or {}).get('analysis', {}).get('summary')
    new_summary = analysis.get('summary')
    if kind == 'final':
        found.append(('final', words['final'].format(recommendation_text(new_summary, words))))
    elif before and ((old_summary or {}).get('recommendation'), (old_summary or {}).get('variant')) != ((new_summary or {}).get('recommendation'), (new_summary or {}).get('variant')):
        found.append(('recommendation', words['recommendation'].format(recommendation_text(old_summary, words), recommendation_text(new_summary, words))))
    old_critical = {item['code'] for item in (before or {}).get('health') or [] if item.get('severity') == 'critical'}
    new_critical = [item['code'] for item in health if item.get('severity') == 'critical' and item['code'] not in old_critical]
    if new_critical:
        found.append(('health', words['health'].format(', '.join(words.get(code, code) for code in new_critical))))
    comparisons = analysis.get('comparisons', [])
    if analysis.get('settings', {}).get('test') == 'sequential' and any(row.get('role') == 'primary' and row.get('significant') for row in comparisons):
        found.append(('significant', words['significant']))
    previous = (before or {}).get('analysis', {}).get('comparisons', [])
    failed = {(row.get('metric'), row.get('variant')) for row in previous if row.get('guardrail') == 'fail'}
    if any(row.get('guardrail') == 'fail' and (row.get('metric'), row.get('variant')) not in failed for row in comparisons):
        found.append(('guardrail', words['guardrail']))
    planned = analysis.get('planned_units') or 0
    old_total = (before or {}).get('analysis', {}).get('total_units') or 0
    if planned and old_total < planned <= (analysis.get('total_units') or 0):
        found.append(('sample', words['sample'].format(int(analysis['total_units']))))
    return found


def payload(style: str, text: str) -> dict:
    if style == 'wecom' or style == 'dingtalk':
        return {'msgtype': 'text', 'text': {'content': text}}
    if style == 'feishu':
        return {'msg_type': 'text', 'content': {'text': text}}
    return {'text': text}


def mail_config():
    """Only the server operator can choose a destination or provide credentials."""
    env = os.environ
    host = env.get('MYBI_SMTP_HOST', '').strip()
    user, password = env.get('MYBI_SMTP_USER'), env.get('MYBI_SMTP_PASSWORD')
    if not host or bool(user) != bool(password):
        return None
    try:
        port = int(env.get('MYBI_SMTP_PORT', '465'))
        sender = Address(addr_spec=env['MYBI_SMTP_FROM'].strip())
        recipient = Address(addr_spec=env['MYBI_EXPERIMENT_MAIL_TO'].strip())
    except (KeyError, ValueError, HeaderParseError, IndexError):
        return None
    if 1 <= port <= 65535 and all(a.username and a.domain for a in (sender, recipient)):
        return host, port, user, password, sender, recipient


def send_mail(title: str, body: str):
    try:
        config = mail_config()
        if not config:
            return
        host, port, user, password, sender, recipient = config
        message = EmailMessage()
        message['From'], message['To'] = sender, recipient
        message['Subject'] = ' '.join(title.splitlines())
        message.set_content(body)
        with smtplib.SMTP_SSL(host, port, timeout=10, context=ssl.create_default_context()) as client:
            if user:
                client.login(user, password)
            client.send_message(message)
    except Exception as error:
        logger.warning('Experiment email failed: %s', error.__class__.__name__)


def post(url: str, style: str, text: str) -> bool:
    try:
        request = urllib.request.Request(url, data=json.dumps(payload(style, text)).encode(), headers={'Content-Type': 'application/json'}, method='POST')
        with urllib.request.urlopen(request, timeout=10) as response:
            response.read(2048)
        return True
    except Exception as error:     # a webhook outage must never affect the computation
        logger.warning('Experiment webhook failed: %s', error.__class__.__name__)
        return False


def valid_webhook(url: str) -> bool:
    return url.startswith('https://') or url.startswith('http://')


def after_result(experiment_id: str, kind: str, before: dict | None, analysis: dict, health: list, result_id: str):
    with SessionLocal.begin() as session:
        experiment = session.get(Experiment, experiment_id)
        if not experiment:
            return
        settings = experiment.document.get('notify') or {}
        subscribed = set(settings.get('events', EVENTS))
        words = TEXT.get(settings.get('language') or 'zh', TEXT['zh'])
        found = [(code, text) for code, text in changes(kind, before, analysis, health, words) if code in subscribed]
        if any(code == 'significant' for code, _ in found) and session.query(ExperimentEvent.id).filter(
                ExperimentEvent.experiment_id == experiment_id, ExperimentEvent.kind == 'alert',
                ExperimentEvent.detail['code'].as_string() == 'significant').first():
            found = [(code, text) for code, text in found if code != 'significant']
        if not found:
            return
        for code, text in found:
            session.add(ExperimentEvent(experiment_id=experiment_id, kind='alert', actor='', detail={'code': code, 'text': text, 'result_id': result_id}))
        title = words['title'].format(experiment.name)
    deliver(settings, title, '\n'.join(text for _, text in found))


def deadlines():
    from .runner import local_now, parse_local
    document = Experiment.document
    end = document['end'].as_string()
    with SessionLocal() as session:
        rows = session.execute(select(Experiment.id, end, document['timezone'].as_string())
                               .where(Experiment.status == 'running', end.is_not(None))).all()
        now_by_zone = {}
        due = {}
        for key, value, zone in rows:
            try:
                when = parse_local(value)
                if zone not in now_by_zone:
                    now_by_zone[zone] = local_now(zone or 'UTC')
                if when and now_by_zone[zone] >= when:
                    event_id = str(uuid5(NAMESPACE_URL, f'mybi:deadline:{key}:{zone}:{when.isoformat()}'))
                    due[event_id] = (key, value, zone, when)
            except (ValueError, KeyError):
                logger.warning('Invalid experiment deadline for %s', key)
        if not due:
            return
        for event_id in session.scalars(select(ExperimentEvent.id).where(ExperimentEvent.id.in_(list(due)))):
            due.pop(event_id)
    for event_id, (key, value, zone, when) in due.items():
        try:
            with SessionLocal.begin() as session:
                item = session.get(Experiment, key)
                if not item or item.status != 'running' or item.document.get('end') != value or item.document.get('timezone') != zone:
                    continue
                settings = item.document.get('notify') or {}
                if 'deadline' not in settings.get('events', []):
                    continue
                words = TEXT.get(settings.get('language'), TEXT['zh'])
                title = words['title'].format(item.name)
                body = words['deadline'].format(when.isoformat(' ', 'minutes'), zone or 'UTC')
                session.add(ExperimentEvent(id=event_id, experiment_id=key, kind='alert', actor='',
                                            detail={'code': 'deadline', 'text': body}))
            deliver(settings, title, body)
        except IntegrityError:
            # Another scheduler may have committed this reminder first.
            with SessionLocal() as session:
                if not session.get(ExperimentEvent, event_id):
                    raise


def deliver(settings, title, body):
    url, style = (settings.get('webhook') or '').strip(), settings.get('style') or 'generic'
    if settings.get('email') is True:
        Thread(target=send_mail, args=(title, body), daemon=True).start()
    if url and valid_webhook(url):
        message = title + '\n' + body
        Thread(target=post, args=(url, style, message), daemon=True).start()


def test(url: str, style: str, language: str) -> bool:
    words = TEXT.get(language, TEXT['zh'])
    return post(url, style, words['title'].format('Test') + '\n' + ('这是一条测试消息' if language == 'zh' else 'This is a test message'))

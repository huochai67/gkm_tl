"""Bounded CI diagnostics. Never serialize provider bodies, URLs, headers or prompts."""
from __future__ import annotations

import json
import os
import re
from collections import Counter, defaultdict

from lib.translation import strategy


def validation_code(reason: str) -> str:
    for fragment, code in (
        ('固定术语', 'term'), ('占位符', 'placeholder'), ('换行', 'newline'), (r'\n', 'newline'), ('标签', 'markup'),
        ('片段', 'segments'), ('空译文', 'empty'), ('数值', 'numbers'),
        ('假名', 'untranslated'), ('未翻译', 'untranslated'), ('方括号', 'brackets'),
    ):
        if fragment in reason:
            return code
    return 'validation'


def error_label(exc: Exception) -> str:
    status = getattr(getattr(exc, 'response', None), 'status_code', None)
    if not status and (match := re.match(r'HTTP (\d{3})\b', str(exc))):
        status = match[1]
    if status:
        return f'HTTP {status}'
    if str(exc) in ('Invalid JSON response from provider', 'Invalid API response', 'OpenAI response missing choices'):
        return str(exc)
    return type(exc).__name__


class TranslationReport:
    def __init__(self, config):
        self.failures = []
        self.by_strategy = defaultdict(Counter)
        self.by_table = defaultdict(Counter)
        self.errors = Counter()
        self.request_errors = Counter()
        self._secrets = [s for s in (
            config.get('llm', {}).get('api_key'), config.get('master', {}).get('refresh_token'),
            os.environ.get('GH_TOKEN'), os.environ.get('GITHUB_TOKEN'),
        ) if s]

    def _clean(self, text):
        for secret in self._secrets:
            text = text.replace(secret, '***')
        return re.sub(r'(?i)\bBearer\s+\S+|\bhttps?://\S+', '[redacted]', text)

    def batch(self, batch, failed):
        context = batch.context
        self.request_errors.update(context.request_errors)
        for item in batch:
            uid = item['uid']
            code = context.first_errors.get(uid)
            stats = ['attempted', 'first_pass' if not code else 'first_failed']
            if code:
                self.errors[code] += 1
            if uid in failed:
                stats.append('failed')
            elif code:
                stats.append('repaired')
            self.by_strategy[strategy(item)].update(stats)
            if item['category'] == 'master':
                self.by_table[item['file']].update(stats)

    def failure(self, state, item, reason, code, rejected=None):
        row = {key: self._clean(item[key]) for key in ('uid', 'file', 'field', 'jp')}
        row.update(segment_id=item['segment_id'], source_hash=item['source_hash'],
                   strategy=strategy(item), code=code, reason=self._clean(reason),
                   rejected=self._clean(rejected) if rejected is not None else None)
        self.failures.append(row)
        detail = row['reason']
        if row['rejected']:
            detail += f"；错误译文：{row['rejected']}"
        state.review(item, detail)

    def write(self, cache, approved, fatal):
        directory = cache / 'reports'
        directory.mkdir(parents=True, exist_ok=True)
        for row in self.failures:
            row['fallback'] = approved.get(row['segment_id'], {}).get('mode')
        for row in self.failures[:10]:
            sample = {k: v[:240] if isinstance(v, str) else v for k, v in row.items()
                      if k in ('uid', 'jp', 'code', 'reason', 'fallback')}
            print('Translation failure: ' + json.dumps(sample, ensure_ascii=False), flush=True)
        report = {
            'fatal': fatal, 'failures': self.failures, 'first_pass_errors': self.errors,
            'request_errors': self.request_errors, 'by_strategy': self.by_strategy, 'by_master_table': self.by_table,
        }
        (directory / 'translation_failures.json').write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')

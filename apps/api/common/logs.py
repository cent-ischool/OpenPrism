"""Log lines: one JSON object each with LOG_FORMAT=json (the chart), readable text otherwise (#126).

Both carry the id of the request or task they belong to, and both are redacted as a whole, tracebacks included, so a
credential in a URL or an exception text does not reach the log. Only the message is written, never a record's extra
fields: Celery puts task arguments there, and those can hold a user's API key."""
import json
import logging
import re
import traceback
from contextvars import ContextVar
from datetime import datetime, timezone

request_id = ContextVar('request_id', default='')
task_id = ContextVar('task_id', default='')

_REDACT = [
    # Credentials in a query string: URL tokens, sign-in tickets, OAuth codes, invitation links.
    (re.compile(r'([?&](?:token|ticket|code|state|invite|key|api_key|apikey|password|secret)=)[^&\s"\'<>]+', re.I), r'\1***'),
    (re.compile(r'\b(Bearer|Basic)\s+[\w.~+/=:-]{8,}', re.I), r'\1 ***'),
    (re.compile(r'\b(ut1|op2|pi1)\.[\w.:=-]+'), r'\1.***'),
    (re.compile(r'\beyJ[\w-]+\.[\w-]+\.[\w-]+'), '***'),
    (re.compile(r'\bsk-[\w-]{8,}'), 'sk-***'),
    (re.compile(r'(\b[a-z][a-z0-9+]*://[^:/@\s]*:)[^@/\s]+@', re.I), r'\1***@'),   # redis://:password@host
]


def redact(text):
    for pattern, by in _REDACT:
        text = pattern.sub(by, text)
    return text


class _Base(logging.Formatter):
    def parts(self, record):
        message = record.getMessage()
        trace = ''
        if record.exc_info and record.exc_info[0]:
            trace = ''.join(traceback.format_exception(*record.exc_info)).rstrip()
        return redact(message), redact(trace)


class TextFormatter(_Base):
    def format(self, record):
        message, trace = self.parts(record)
        ref = request_id.get()
        line = f'{self.formatTime(record)} {record.levelname} {record.name}: {message}' + (f' [{ref}]' if ref else '')
        return f'{line}\n{trace}' if trace else line


class JsonFormatter(_Base):
    def format(self, record):
        message, trace = self.parts(record)
        out = {'time': datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z'),
               'level': record.levelname, 'logger': record.name, 'message': message}
        if request_id.get():
            out['request_id'] = request_id.get()
        if task_id.get():
            out['task_id'] = task_id.get()
        # The one structured extra: written by observability.py, which knows what is in it.
        for key, value in (getattr(record, 'access', None) or {}).items():
            out[key] = redact(value) if isinstance(value, str) else value
        if trace:
            out['exception'] = trace
        return json.dumps(out, ensure_ascii=False)

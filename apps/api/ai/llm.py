"""OpenAI-compatible chat client (port of apps/backend/src/services/llmService.js).

API keys are never stored: they are passed in per call (or read from the worker's environment).
"""
import asyncio
import os
import re
from contextlib import contextmanager
from contextvars import ContextVar

import httpx
from django.conf import settings

from .ssrf import BlockedEndpoint, assert_public_url
from .stream import Message, StreamError

DEFAULT_ENDPOINT = 'https://api.openai.com/v1/chat/completions'
CANCEL_CHECK_SECONDS = 0.5  # also how often the text of a streamed answer is reported


MAX_TOKENS_PER_CALL = 1_000_000_000  # the number comes from the provider: nonsense must not overflow the column
_meter = ContextVar('llm_meter', default=None)


@contextmanager
def metered(add):
    """Call `add(input_tokens, output_tokens)` after every model call in this context whose provider reports them."""
    token = _meter.set(add)
    try:
        yield
    finally:
        _meter.reset(token)


def _tokens(usage, *names):
    for name in names:
        n = usage.get(name)
        if isinstance(n, int) and not isinstance(n, bool) and n > 0:
            return min(n, MAX_TOKENS_PER_CALL)
    return 0


def _report(usage):
    add = _meter.get()
    if add is None or not isinstance(usage, dict):  # nobody counts, or the provider does not say
        return
    used = _tokens(usage, 'prompt_tokens', 'input_tokens'), _tokens(usage, 'completion_tokens', 'output_tokens')
    if any(used):
        add(*used)


class Cancelled(Exception):
    """The user cancelled the request: stop spending tokens and drop the result."""


async def _post(client, url, answer, **kwargs):
    """POST; with `answer` (a stream.Message), the pieces of a streamed reply go into it as they arrive."""
    if answer is None:
        return await client.post(url, **kwargs)
    async with client.stream('POST', url, **kwargs) as res:
        if res.status_code >= 400 or not _is_stream(res):
            await res.aread()  # an error, or a provider that ignores `stream` and answers in one piece
        else:
            async for data in res.aiter_bytes():
                answer.feed(data)
            answer.end()
        return res


def _is_stream(res):
    return 'text/event-stream' in res.headers.get('content-type', '')


async def _watch(url, cancelled=None, answer=None, on_text=None, **kwargs):
    """POST, but drop the connection (so the provider can stop generating) and raise Cancelled once `cancelled()` is
    true, and tell `on_text` what `answer` says so far whenever that has changed. Both are called on the event loop, so
    they must be quick and must not use the database."""
    reported = ''
    async with httpx.AsyncClient() as client:
        call = asyncio.create_task(_post(client, url, answer, **kwargs))
        try:
            while not call.done():
                if cancelled and cancelled():
                    raise Cancelled()
                if answer and answer.text() != reported:
                    reported = answer.text()
                    on_text(reported)
                await asyncio.wait({call}, timeout=CANCEL_CHECK_SECONDS)
            return call.result()
        finally:
            call.cancel()
            await asyncio.wait({call})


def normalize_chat_endpoint(endpoint):
    url = (endpoint or '').strip().rstrip('/')
    if not url:
        return DEFAULT_ENDPOINT
    if re.search(r'/chat/completions$', url, re.I):
        return url
    if re.search(r'/v1$', url, re.I):
        return f'{url}/chat/completions'
    if re.search(r'/v1/', url, re.I):
        return url
    return f'{url}/v1/chat/completions'


def resolve_config(cfg=None):
    """The request's endpoint, key and model, or, when it brings no key, the worker's OPENPRISM_LLM_* as a whole: the
    operator's key is only ever sent to the operator's endpoint (a request naming its own endpoint without a key would
    otherwise receive it), and with the operator's model."""
    cfg = cfg or {}
    key = (cfg.get('apiKey') or cfg.get('api_key') or '').strip()
    if not key:
        cfg = {}
    return {
        'endpoint': (cfg.get('endpoint') or os.environ.get('OPENPRISM_LLM_ENDPOINT') or DEFAULT_ENDPOINT).strip(),
        'api_key': key or os.environ.get('OPENPRISM_LLM_API_KEY', '').strip(),
        'model': (cfg.get('model') or os.environ.get('OPENPRISM_LLM_MODEL') or 'gpt-4o-mini').strip(),
    }


def chat_raw(messages, cfg=None, tools=None, temperature=0.2, cancelled=None, on_text=None):
    """POST a chat completion. Returns {'ok': True, 'message': {...}} or {'ok': False, 'error': str}. With `cancelled`
    (a function), raises Cancelled soon after it becomes true, also in the middle of the call. With `on_text` (a
    function), asks for a streamed answer and calls it with all the text so far, about twice a second."""
    c = resolve_config(cfg)
    if not c['api_key']:
        return {'ok': False, 'error': 'OPENPRISM_LLM_API_KEY not set'}
    url = normalize_chat_endpoint(c['endpoint'])
    try:
        assert_public_url(url)
    except BlockedEndpoint as exc:
        return {'ok': False, 'error': str(exc)}
    body = {'model': c['model'], 'messages': messages}
    # Some reasoning models accept only the default temperature; OPENPRISM_LLM_TEMPERATURE=default omits it.
    if os.environ.get('OPENPRISM_LLM_TEMPERATURE', '').strip().lower() != 'default':
        body['temperature'] = temperature
    # e.g. gpt-6-luna refuses function tools unless reasoning_effort is 'none'.
    effort = os.environ.get('OPENPRISM_LLM_REASONING_EFFORT', '').strip()
    if effort:
        body['reasoning_effort'] = effort
    if tools:
        body['tools'] = tools
    kwargs = {'headers': {'Authorization': f"Bearer {c['api_key']}"}, 'timeout': settings.LLM_TIMEOUT_SECONDS,
              'follow_redirects': False}
    answer = Message() if on_text else None
    try:
        if on_text:
            streamed = {**body, 'stream': True}
            res = asyncio.run(_watch(url, cancelled, answer, on_text, json={**streamed, 'stream_options': {'include_usage': True}}, **kwargs))
            if res.status_code in (400, 422) and re.search('stream_options|include_usage', res.text):  # only that is unknown
                res = asyncio.run(_watch(url, cancelled, answer, on_text, json=streamed, **kwargs))
            if res.status_code in (400, 422) and 'stream' in res.text.lower():  # this model or provider cannot stream
                res = asyncio.run(_watch(url, cancelled, json=body, **kwargs))
        elif cancelled:
            res = asyncio.run(_watch(url, cancelled, json=body, **kwargs))
        else:
            res = httpx.post(url, json=body, **kwargs)
    except httpx.HTTPError as exc:
        return {'ok': False, 'error': f'LLM request failed: {exc}'}
    except StreamError as exc:
        return {'ok': False, 'error': str(exc)}
    if answer and res.status_code < 400 and _is_stream(res):
        _report(answer.usage)
        return {'ok': True, 'message': answer.message()}
    if res.status_code >= 400:
        return {'ok': False, 'error': res.text or f'Request failed with {res.status_code}'}
    if 'application/json' not in res.headers.get('content-type', ''):
        return {'ok': False, 'error': res.text or 'Non-JSON response from provider.'}
    try:
        data = res.json()
        _report(data.get('usage') if isinstance(data, dict) else None)  # paid for, whatever the rest looks like
        message = data['choices'][0]['message']
    except (ValueError, KeyError, IndexError, TypeError):
        return {'ok': False, 'error': 'Response JSON parse failed.'}
    return {'ok': True, 'message': message}


def chat(messages, cfg=None, cancelled=None):
    """Plain completion. Returns {'ok': True, 'content': str} or {'ok': False, 'error': str}."""
    res = chat_raw(messages, cfg, cancelled=cancelled)
    if not res['ok']:
        return res
    return {'ok': True, 'content': res['message'].get('content') or ''}

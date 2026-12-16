"""OpenAI-compatible transport for the existing AGY analysis contracts."""
from __future__ import annotations

import base64
import json
import mimetypes
import socket
import subprocess
import urllib.error
import urllib.request
from pathlib import Path

from .runtime import _environment_value


def invoke(arguments: list[str], account_id: str, timeout: float, image: Path | None = None) -> subprocess.CompletedProcess[str]:
    def argument(name: str, default: str = '') -> str:
        return arguments[arguments.index(name) + 1] if name in arguments else default

    prefix = 'OMNIROUTE_' + account_id.upper().replace('-', '_')
    key = _environment_value(prefix + '_API_KEY')
    if not key:
        raise ValueError(f'Missing {prefix}_API_KEY')
    base = _environment_value('OMNIROUTE_BASE_URL').rstrip('/')
    if not base:
        raise ValueError('Missing OMNIROUTE_BASE_URL')
    prompt = argument('-p') or argument('--print')
    if not prompt:
        raise ValueError('OmniRoute request requires a prompt')
    model = _environment_value('OMNIROUTE_MODEL') or argument('--model')
    if not model:
        raise ValueError('OmniRoute request requires a model')
    content: str | list[dict] = prompt
    if image is not None:
        prompt = prompt.removeprefix(f'Analyze @{image.resolve()}.\n\n')
        mime = mimetypes.guess_type(image.name)[0]
        if mime not in {'image/jpeg', 'image/png', 'image/webp'}:
            raise ValueError('Unsupported OmniRoute image type')
        encoded = base64.b64encode(image.read_bytes()).decode('ascii')
        content = [{'type': 'text', 'text': prompt}, {'type': 'image_url', 'image_url': {'url': f'data:{mime};base64,{encoded}'}}]
    payload = {
        'model': model if '/' in model else 'agy/' + model,
        'messages': [{'role': 'user', 'content': content}],
        'reasoning_effort': argument('--effort', 'low'),
        'stream': False,
        'max_tokens': 32768,
    }
    request = urllib.request.Request(base + '/chat/completions', data=json.dumps(payload, ensure_ascii=False).encode('utf-8'), headers={'Authorization': 'Bearer ' + key, 'Content-Type': 'application/json'}, method='POST')
    expected = _environment_value(prefix + '_CONNECTION_ID')
    if expected:
        request.add_header('x-omniroute-connection', expected)
    # The gateway is local to the worker; AGY's upstream proxy belongs to OmniRoute.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    status = 200
    try:
        with opener.open(request, timeout=timeout) as response:
            raw = response.read(16 * 1024 * 1024)
            headers = response.headers
    except urllib.error.HTTPError as exc:
        status = exc.code
        raw = exc.read(1024 * 1024)
        headers = exc.headers
    except (socket.timeout, TimeoutError) as exc:
        raise subprocess.TimeoutExpired('omniroute', timeout) from exc
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, (socket.timeout, TimeoutError)):
            raise subprocess.TimeoutExpired('omniroute', timeout) from exc
        raw = json.dumps({'error': {'message': 'OmniRoute connection failed'}}).encode()
        headers = {}
        status = 503
    try:
        body = json.loads(raw)
        if status != 200 or body.get('error'):
            error = body.get('error') or {}
            message = str(error.get('message') or error) if isinstance(error, dict) else str(error)
            lowered = message.casefold()
            quota = any(marker in lowered for marker in ('quota reached', 'quota exhausted', 'quota_exhausted', 'insufficient_quota', 'exhausted quota'))
            quota = quota or ('resource has been exhausted' in lowered and 'quota' in lowered)
            if isinstance(error, dict):
                quota = quota or str(error.get('code', '')).casefold() in {'quota_exhausted', 'insufficient_quota'}
            if quota:
                delay = str(headers.get('Retry-After') or '').strip()
                message = 'Individual quota reached. ' + message
                if delay.isdigit() and 'resets in' not in lowered:
                    message += f' Resets in {delay}s.'
            elif status == 401:
                message = 'Unauthorized: ' + message
            raise ValueError(f'OmniRoute HTTP {status}: {message}')
        selected = headers.get('X-OmniRoute-Selected-Connection-Id')
        if expected and selected != expected:
            raise ValueError('OmniRoute selected an unexpected account')
        text = body['choices'][0]['message']['content']
        if not isinstance(text, str) or not text.strip():
            raise ValueError('OmniRoute returned empty response text')
        envelope = {'status': 'SUCCESS', 'response': text, 'usage': body.get('usage') or {}}
        return subprocess.CompletedProcess(['omniroute'], 0, json.dumps(envelope, ensure_ascii=False), '')
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        message = str(exc).replace(key, '[REDACTED]')[:2000]
        return subprocess.CompletedProcess(['omniroute'], 1, json.dumps({'status': 'ERROR', 'error': message}), '')

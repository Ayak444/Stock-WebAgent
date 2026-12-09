"""Process-local AI isolation and bounded, credential-free routing audit."""
import hashlib
import logging
import math
import os
import threading
import time
from collections import Counter, deque
from contextvars import ContextVar
import requests

logger = logging.getLogger('routing')
counts = Counter()
DEFAULT_GROQ_MODEL = 'openai/gpt-oss-120b'
GPT_OSS_MODELS = frozenset({'openai/gpt-oss-20b', 'openai/gpt-oss-120b'})
GPT_OSS_COMPLETION_CAP = 4096
STANDARD_COMPLETION_CAP = 1500
MAX_PROVIDER_PROMPT_CHARS = 16_000
AI_CALLER_REQUESTS_PER_MINUTE = 12
AI_CALLER_ATTEMPTS_PER_MINUTE = 10
AI_SITE_ATTEMPTS_PER_MINUTE = 24
AI_SITE_ATTEMPTS_PER_DAY = 300
AI_CALLER_CAPACITY = 512
ai_caller = ContextVar('ai_caller', default=None)

_AI_ERROR_MESSAGES = {
    'ai_not_configured': 'AI 尚未設定，請聯絡管理員',
    'ai_busy': 'AI 忙碌，請稍後再試',
    'ai_circuit_open': 'AI 暫停呼叫，請稍後再試或聯絡管理員',
    'ai_auth_failed': 'AI 驗證失敗，請聯絡管理員',
    'ai_rate_limited': 'Groq 額度或速率受限，請稍後重試',
    'ai_caller_limited': '目前的 AI 使用次數已達上限，請稍後重試',
    'ai_site_limited': '本站 AI 額度已達上限，請稍後重試',
    'ai_input_too_large': '傳給 AI 的文字過長，請縮短內容後重試',
    'ai_request_rejected': 'AI 請求未被接受，請聯絡管理員',
    'ai_timeout': 'AI 回應逾時，請稍後再試',
    'ai_network_error': 'AI 連線失敗，請稍後再試',
    'ai_provider_error': 'AI 供應商服務暫時異常，請稍後再試',
    'ai_malformed_response': 'AI 回傳格式異常，請稍後再試',
    'ai_incomplete_response': 'AI 回覆尚未完成，請稍後再試',
    'ai_unavailable': 'AI 服務暫時無法使用，請稍後再試',
}

def audit(task, source, outcome):
    counts[(task, source, outcome)] += 1
    logger.info('route task=%s source=%s outcome=%s', task, source, outcome)

class AIUnavailable(RuntimeError):
    """An allowlisted error code and static, credential-free public message."""

    def __init__(self, code='ai_unavailable', retry_after=None):
        self.code = code if code in _AI_ERROR_MESSAGES else 'ai_unavailable'
        self.message = _AI_ERROR_MESSAGES[self.code]
        self.retry_after = retry_after
        super().__init__(self.message)

    def response(self):
        result = {'status': 'error', 'code': self.code, 'message': self.message}
        if self.retry_after is not None:
            result['retry_after'] = self.retry_after
        return result


def _window_delay(timestamps, limit, seconds, now):
    while timestamps and timestamps[0] <= now - seconds:
        timestamps.popleft()
    return timestamps[0] + seconds - now if len(timestamps) >= limit else 0


class _AIQuota:
    def __init__(self):
        self._lock = threading.Lock()
        self._callers = {}
        self._minute = deque()
        self._day = deque()

    @staticmethod
    def _last_use(windows):
        return max(window[-1] for window in windows if window)

    def consume(self, *, attempt):
        caller = ai_caller.get()
        if caller is None and not attempt:
            return

        with self._lock:
            now = time.monotonic()
            site_delay = max(_window_delay(self._minute, AI_SITE_ATTEMPTS_PER_MINUTE, 60, now),
                             _window_delay(self._day, AI_SITE_ATTEMPTS_PER_DAY, 86_400, now))
            if site_delay:
                raise AIUnavailable('ai_site_limited', math.ceil(site_delay))

            if caller is not None:
                if caller not in self._callers:
                    for key, windows in list(self._callers.items()):
                        if self._last_use(windows) <= now - 60:
                            del self._callers[key]
                    if len(self._callers) >= AI_CALLER_CAPACITY:
                        next_slot = min(self._last_use(windows) for windows in self._callers.values()) + 60
                        raise AIUnavailable('ai_caller_limited', max(1, math.ceil(next_slot - now)))
                    self._callers[caller] = (deque(), deque())

                admissions, attempts = self._callers[caller]
                delay = _window_delay(attempts, AI_CALLER_ATTEMPTS_PER_MINUTE, 60, now)
                if not attempt:
                    delay = max(delay, _window_delay(admissions, AI_CALLER_REQUESTS_PER_MINUTE, 60, now))
                if delay:
                    raise AIUnavailable('ai_caller_limited', math.ceil(delay))
                (attempts if attempt else admissions).append(now)

            if attempt:
                self._minute.append(now)
                self._day.append(now)


class AIGateway:
    def __init__(self):
        self.lock = threading.Lock()
        self.fingerprint = None
        self.blocked_until = 0
        self.failures = 0
        self._quota = _AIQuota()

    def admit_request(self):
        """Limit public work before news, RAG or other data collection starts."""
        self._quota.consume(attempt=False)

    def _failed(self, code):
        self.failures += 1
        if self.failures >= 3:
            self.blocked_until = time.monotonic() + 60
        audit('ai', 'groq', 'failed')
        raise AIUnavailable(code) from None

    def complete(self, payload):
        key = os.getenv('GROQ_API_KEY') or os.getenv('MAIAGENT_API_KEY', '')
        model = os.getenv('GROQ_MODEL', DEFAULT_GROQ_MODEL).strip() or DEFAULT_GROQ_MODEL
        if not key:
            raise AIUnavailable('ai_not_configured')
        fingerprint = hashlib.sha256(key.encode()).digest()
        # Serialize calls so concurrent requests cannot bypass an authentication failure.
        if not self.lock.acquire(timeout=2):
            raise AIUnavailable('ai_busy')
        try:
            if fingerprint != self.fingerprint:
                self.fingerprint, self.blocked_until, self.failures = fingerprint, 0, 0
            if time.monotonic() < self.blocked_until:
                audit('ai', 'groq', 'circuit_open')
                raise AIUnavailable('ai_circuit_open')
            try:
                # Completion budgets and reasoning settings are server-owned.
                if not isinstance(payload, dict):
                    raise TypeError('invalid payload')
                messages = payload.get('messages', [])
                if (not isinstance(messages, list) or len(messages) > 8
                        or any(not isinstance(message, dict) or not isinstance(message.get('content'), str)
                               for message in messages)
                        or sum(len(message['content']) for message in messages) > MAX_PROVIDER_PROMPT_CHARS):
                    raise AIUnavailable('ai_input_too_large')
                request_payload = {name: value for name, value in payload.items() if name not in {
                    'max_tokens', 'max_completion_tokens', 'reasoning_effort',
                    'include_reasoning', 'reasoning_format'}}
                request_payload['model'] = model
                if model in GPT_OSS_MODELS:
                    request_payload.update(max_completion_tokens=GPT_OSS_COMPLETION_CAP,
                                           reasoning_effort='low', include_reasoning=False)
                else:
                    request_payload['max_tokens'] = STANDARD_COMPLETION_CAP
                self._quota.consume(attempt=True)
                response = requests.post(
                    'https://api.groq.com/openai/v1/chat/completions',
                    headers={'Authorization': f'Bearer {key}'},
                    json=request_payload, timeout=(5, 30), allow_redirects=False)
                if response.status_code in (401, 403):
                    self.blocked_until = float('inf')
                    raise AIUnavailable('ai_auth_failed')
                if response.status_code == 429:
                    try:
                        delay = min(300, max(30, float(response.headers.get('Retry-After', 60))))
                    except (TypeError, ValueError):
                        delay = 60
                    self.blocked_until = time.monotonic() + delay
                    raise AIUnavailable('ai_rate_limited', math.ceil(delay))
                if response.status_code in (400, 404, 422):
                    audit('ai', 'groq', f'rejected_{response.status_code}')
                    raise AIUnavailable('ai_request_rejected')
                response.raise_for_status()
                choice = response.json()['choices'][0]
                if not isinstance(choice, dict):
                    raise ValueError('invalid choice')
                if choice.get('finish_reason') == 'length':
                    self._failed('ai_incomplete_response')
                content = choice['message']['content']
                if not isinstance(content, str) or not content.strip():
                    raise ValueError('empty content')
                self.failures = 0
                audit('ai', 'groq', 'success')
                return content
            except AIUnavailable:
                audit('ai', 'groq', 'unavailable')
                raise
            except requests.Timeout:
                self._failed('ai_timeout')
            except requests.HTTPError as exc:
                status = getattr(exc.response, 'status_code', None)
                self._failed('ai_provider_error' if isinstance(status, int) and
                             500 <= status <= 599 else 'ai_request_rejected')
            except (ValueError, KeyError, IndexError, TypeError):
                self._failed('ai_malformed_response')
            except requests.RequestException:
                self._failed('ai_network_error')
        finally:
            self.lock.release()

ai_gateway = AIGateway()

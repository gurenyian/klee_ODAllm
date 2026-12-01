"""Optional durable token accounting for a bounded generation experiment.

Reserve the service's documented full context limit before each HTTP attempt,
including SDK retries. Settle only when the service returns usage. Interrupted
or unmetered attempts retain their reservation; they are not reported as usage.
Only counts and request metadata are persisted, never prompts or credentials.
"""
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import uuid


class TokenBudgetExceeded(RuntimeError):
    pass


class TokenLedger:
    def __init__(self, config):
        self.path = Path(config['ledger'])
        self.limit = int(config['limit'])
        self.reservation = int(config['context_window'])
        self.model = config['model']
        if not 0 < self.reservation <= self.limit:
            raise ValueError('Invalid total token budget or service context limit')

    @contextmanager
    def _edit(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.with_suffix('.lock').open('a+b') as lock:
            lock.seek(0, 2)
            if not lock.tell():
                lock.write(b'0'); lock.flush()
            lock.seek(0)
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            try:
                state = json.loads(self.path.read_text(encoding='utf-8')) if self.path.exists() else dict(
                    limit=self.limit, context_reservation=self.reservation, model=self.model, attempts=[])
                if (state['limit'], state['context_reservation'], state['model']) != (
                        self.limit, self.reservation, self.model):
                    raise ValueError('Token budget changed within a frozen experiment')
                yield state
                actual = sum(a.get('total_tokens', 0) for a in state['attempts'])
                reserved = sum(a['reserved_tokens'] for a in state['attempts'] if 'total_tokens' not in a)
                state.update(actual_reported_tokens=actual, unresolved_reserved_tokens=reserved,
                             available_tokens=self.limit-actual-reserved)
                temporary = self.path.with_suffix('.tmp-'+str(os.getpid()))
                temporary.write_text(json.dumps(state, indent=2), encoding='utf-8')
                os.replace(temporary, self.path)
            finally:
                lock.seek(0)
                if os.name == 'nt':
                    msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(lock.fileno(), fcntl.LOCK_UN)

    def reserve(self, model, endpoint):
        if model != self.model:
            raise ValueError('Request model differs from frozen token budget')
        denied = False
        identifier = uuid.uuid4().hex
        with self._edit() as state:
            charged = sum(a.get('total_tokens', a['reserved_tokens']) for a in state['attempts'])
            if state.get('service_context_bound_violation') or charged + self.reservation > self.limit:
                state['last_denial'] = 'Insufficient remaining tokens for one service-context reservation'
                denied = True
            else:
                state['attempts'].append(dict(id=identifier, endpoint=endpoint,
                    started_utc=datetime.now(timezone.utc).isoformat(),
                    reserved_tokens=self.reservation, status='pending_or_usage_unknown'))
        if denied:
            raise TokenBudgetExceeded('Experiment token budget exhausted (including unresolved reservations)')
        return identifier

    def settle(self, identifier, status_code, payload):
        usage = (payload.get('usage') or {}) if isinstance(payload, dict) else {}
        if not isinstance(usage, dict):
            usage = {}
        incoming = usage.get('prompt_tokens', usage.get('input_tokens'))
        outgoing = usage.get('completion_tokens', usage.get('output_tokens'))
        with self._edit() as state:
            attempt = next(a for a in state['attempts'] if a['id'] == identifier)
            attempt['http_status'] = status_code
            if all(type(n) is int and n >= 0 for n in (incoming, outgoing)):
                reported_total = usage.get('total_tokens')
                total = max(incoming+outgoing, reported_total if type(reported_total) is int else 0)
                attempt.update(status='usage_reported', input_tokens=incoming,
                               output_tokens=outgoing, total_tokens=total)
                if total > self.reservation:
                    state['service_context_bound_violation'] = True
                    # Keep the actual value and prevent subsequent reservations.
                    attempt['reserved_tokens'] = total
            else:
                attempt['status'] = 'response_without_usage_reserved'


def install_budget_hooks(client, config):
    ledger = TokenLedger(config)

    def before(request):
        if request.method != 'POST' or not request.url.path.endswith(('/chat/completions', '/responses')):
            return
        payload = json.loads(request.content)
        identifier = ledger.reserve(payload.get('model'), request.url.path.rsplit('/', 1)[-1])
        request.extensions['oda_token_attempt'] = identifier

    def after(response):
        identifier = response.request.extensions.get('oda_token_attempt')
        if not identifier:
            return
        response.read()
        try:
            payload = response.json()
        except ValueError:
            payload = {}
        ledger.settle(identifier, response.status_code, payload)

    client.event_hooks['request'].append(before)
    client.event_hooks['response'].append(after)
    return ledger

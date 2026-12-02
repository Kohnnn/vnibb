"""The DNSE import command must refuse before credentials or side effects."""

import json
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import pytest


@pytest.mark.parametrize(
    ("environment", "enabled"),
    [("test", "false"), ("development", "true"), ("staging", "true"), ("production", "true")],
)
@pytest.mark.parametrize("invocation", ["ordinary", "noargs", "malformed", "help", "shorthelp", "mixedhelp"])
def test_dnse_command_cold_start_refuses_before_credentials_or_side_effects(
    environment, enabled, invocation
):
    script = Path(__file__).resolve().parents[2] / "scripts" / "import_dnse_daily.py"
    # Guard at process start, before imports: no actual provider values are used.
    probe = """
import os, runpy, socket, sys
from collections.abc import MutableMapping
class Guarded(MutableMapping):
    def __init__(self, original): self.original = original
    def __getitem__(self, key):
        if key in {'DNSE_API_KEY', 'DNSE_API_SECRET'}:
            raise AssertionError('credential read before refusal')
        return self.original[key]
    def __setitem__(self, key, value): self.original[key] = value
    def __delitem__(self, key): del self.original[key]
    def __iter__(self): return iter(self.original)
    def __len__(self): return len(self.original)
def forbidden(*args, **kwargs): raise AssertionError('network access before refusal')
os.environ = Guarded(os.environ)
socket.socket.connect = forbidden
sys.argv = sys.argv[1:]
try:
    runpy.run_path(sys.argv[0], run_name='__main__')
except SystemExit as exc:
    status = exc.code
else:
    raise AssertionError('command did not exit')
assert not any(name.startswith('vnibb.') for name in sys.modules)
assert 'sqlalchemy' not in sys.modules
raise SystemExit(status)
"""
    # UUIDs are invented at runtime, never provider data or credentials.
    key, secret, signature = (uuid4().hex for _ in range(3))
    arguments = {
        "ordinary": ["--symbols", "DEMO", "--start", "2001-02-03", "--end", "2001-02-04"],
        "noargs": [],
        "malformed": ["--start", secret],
        "help": ["--help"],
        "shorthelp": ["-h"],
        "mixedhelp": ["--help", secret],
    }[invocation]
    result = subprocess.run(
        [sys.executable, "-c", probe, str(script), *arguments],
        env={
            "ENVIRONMENT": environment,
            "DNSE_ENABLED": enabled,
            "DNSE_API_KEY": key,
            "DNSE_API_SECRET": secret,
            "X_SIGNATURE": signature,
        },
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == (0 if invocation in {"help", "shorthelp"} else 2), result.stderr
    if invocation in {"help", "shorthelp"}:
        assert not result.stderr
        assert "--symbols" in result.stdout and "unavailable" in result.stdout
    else:
        assert not result.stdout
        assert json.loads(result.stderr)["reason"] == "dnse_authorization_missing"
    assert all(value not in result.stdout + result.stderr for value in (key, secret, signature))


def test_dnse_modules_cold_start_refuses_without_infrastructure():
    """Importing the modules and calling the gate must not load infrastructure.

    A fresh interpreter installs an import guard *before* any ``vnibb`` import.
    It blocks settings/credentials, the engine/database, the cache and HTTP
    clients. The only permitted work is loading the exception hierarchy and
    raising the typed authorization refusal.
    """
    api_root = Path(__file__).resolve().parents[2]
    probe = rf"""
import asyncio
import builtins
import json
import os
import sys
from datetime import date

sys.path.insert(0, {str(api_root)!r})
forbidden = {{
    'httpx', 'aiohttp', 'sqlalchemy', 'pydantic_settings',
    'vnibb.core.config', 'vnibb.core.database', 'vnibb.core.cache',
}}
real_import = builtins.__import__


def guarded(name, *args, **kwargs):
    if name in forbidden or name.startswith(tuple(prefix + '.' for prefix in forbidden)):
        raise AssertionError('infrastructure imported before refusal: ' + name)
    return real_import(name, *args, **kwargs)


builtins.__import__ = guarded
import vnibb.providers.dnse_daily as daily
import vnibb.services.dnse_sync as sync
assert not [name for name in sys.modules if name in forbidden]

refusals = []
for call in (
    lambda: daily.dnse_get('/price/ohlc'),
    daily.ensure_configured,
    lambda: sync.sync_daily_prices(['VNM'], date(2000, 1, 3), date(2000, 1, 4)),
):
    try:
        result = call()
        if asyncio.iscoroutine(result):
            asyncio.run(result)
    except daily.DNSEAuthorizationError as exc:
        refusals.append(exc.reason)
    else:
        raise AssertionError('call did not refuse')
assert refusals == ['dnse_authorization_missing'] * 3
assert issubclass(daily.DNSEAuthorizationError, daily.DNSEConfigError)
assert issubclass(daily.ProviderError, __import__('vnibb.core.exceptions', fromlist=['ProviderError']).ProviderError)
assert not [name for name in sys.modules if name in forbidden]
print(json.dumps({{'refusals': refusals}}))
"""
    # Invented values: the guard must not consult any provider credential even
    # when an operator has supplied one.
    key, secret = (uuid4().hex for _ in range(2))
    result = subprocess.run(
        [sys.executable, "-c", probe],
        env={
            "ENVIRONMENT": "production",
            "DNSE_ENABLED": "true",
            "DNSE_API_KEY": key,
            "DNSE_API_SECRET": secret,
            "DATABASE_URL": "postgresql+asyncpg://guard:guard@127.0.0.1:1/guard",
        },
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["refusals"] == ["dnse_authorization_missing"] * 3
    assert key not in result.stdout + result.stderr and secret not in result.stdout + result.stderr

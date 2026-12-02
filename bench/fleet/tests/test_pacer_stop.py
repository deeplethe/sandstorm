"""A capacity refusal must release workers waiting for the next rate tick."""
import subprocess
import sys
from pathlib import Path

import pytest

FLEET = Path(__file__).parents[1]
PROGRAM = """
from types import SimpleNamespace
import loadtest
through = __import__('sys').argv[1] == 'true'
class Client:
    def __init__(self, *args): pass
    def call(self, method, path, *args, **kwargs):
        if path == '/healthz': return 200, 'ok', 0
        if path == '/v1/nodes':
            return 200, [dict(id='node', pool='default', connected=True, free_mib=4096, psi_some_avg10=0, max_sandboxes=None)], 0
        if method == 'POST':
            # Let the other worker enter gate.acquire while this request
            # is in flight, as it would for a real network round trip.
            __import__('time').sleep(0.1)
            return 503, {'error': 'full'}, 0.1
        if path == '/v1/sandboxes': return 200, [], 0
        return 200, '', 0
loadtest.Client = Client
args = SimpleNamespace(master='http://test', token='t', token_file=None, ca=None, timeout=1,
    pool='default', allow_existing=False, total=2, concurrency=2, template='py', tag=None,
    rate=100 if through else 0.1, through_refusals=through, settle_secs=0, hold_secs=0,
    touch=False, keep=False)
result = loadtest.run(args)
assert result['creates']['attempted'] == (2 if through else 1), result
"""


@pytest.mark.parametrize("through", [False, True])
def test_refusal_wakes_the_pacer_and_drains_workers(through):
    result = subprocess.run(
        [sys.executable, "-c", PROGRAM, str(through).lower()], cwd=FLEET,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=3,
    )
    assert result.returncode == 0, result.stdout

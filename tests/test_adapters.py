"""Offline regressions for desktop adapter startup and readiness failures."""
import json
import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import hub


class AdapterTests(unittest.TestCase):
    def test_workbuddy_selects_shipped_lite_bundle(self):
        with patch.object(hub, 'find_node', return_value='node'), \
             patch.object(hub, 'find_workbuddy_cli', return_value='/wb/cli/bin/codebuddy'), \
             patch.object(hub.os.path, 'isfile', return_value=True), \
             patch.object(hub, 'run_cmd', return_value=(0, 'WB_OK', '', False)) as run:
            ok, raw = hub.ask_workbuddy('ping')
        self.assertTrue(ok, raw)
        self.assertEqual(run.call_args.kwargs['env'].get('CODEBUDDY_FORCE_LITE_WB_BUNDLE'), '1')

    def test_auth_failure_is_not_a_successful_reply(self):
        with patch.object(hub, 'find_node', return_value='node'), \
             patch.object(hub, 'find_workbuddy_cli', return_value='/wb/cli/bin/codebuddy'), \
             patch.object(hub, 'run_cmd', return_value=(0, 'Authentication required. Please use /login', '', False)):
            ok, raw = hub.ask_workbuddy('ping')
        self.assertFalse(ok)
        self.assertIn('登录', raw)

    def test_doubao_stops_when_new_chat_fails(self):
        def remote(args, timeout=120):
            data = {'ok': False, 'error': 'new chat unavailable'} if args[0] == 'call' else {'ok': True}
            return {'rc': 0, 'data': data, 'stderr': '', 'timed_out': False}, None
        with patch.object(hub, '_doubao_run', side_effect=remote) as run:
            ok, raw = hub.ask_doubao('ping', timeout_sec=2)
        self.assertFalse(ok)
        self.assertIn('new chat unavailable', raw)
        self.assertNotIn('ask', [c.args[0][0] for c in run.call_args_list])

    def test_doubao_waits_for_composer(self):
        states = iter([None, 1])
        def remote(args, timeout=120):
            if args[0] == 'status':
                data = {'ok': True, 'page': {'composerChars': next(states, 1)}}
            elif args[0] == 'ask':
                data = {'ok': True, 'reply': 'DB_OK'}
            else:
                data = {'ok': True}
            return {'rc': 0, 'data': data, 'stderr': '', 'timed_out': False}, None
        with patch.object(hub, '_doubao_run', side_effect=remote) as run, patch.object(hub.time, 'sleep'):
            ok, raw = hub.ask_doubao('ping', timeout_sec=2)
        self.assertTrue(ok, raw)
        calls = [c.args[0][0] for c in run.call_args_list]
        self.assertGreaterEqual(calls.count('status'), 2)

    def test_status_probe_returns_all_results(self):
        with patch.object(hub, 'ask_codex', return_value=(True, 'C')), \
             patch.object(hub, 'ask_antigravity', return_value=(True, 'A')), \
             patch.object(hub, 'ask_workbuddy', return_value=(False, 'login required')), \
             patch.object(hub, 'ask_doubao', return_value=(True, 'D')):
            ok, raw = hub.hub_status(probe=True)
        self.assertTrue(ok)
        self.assertEqual(set(json.loads(raw)['probe']), set(hub.AGENTS))


if __name__ == '__main__':
    unittest.main()

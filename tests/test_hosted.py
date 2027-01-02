"""Hosted boundaries exercised without network accounts or production records."""
import copy
import http.client
import json
import threading
import unittest
import urllib.error
import uuid
from collections import OrderedDict
from unittest.mock import MagicMock, Mock, patch

from traceweave.hosted import COOKIE, HostedHandler, HostedServer, OperationalMetrics, RemoteError, Store, restore, snapshot


class MemoryStore:
    def __init__(self):
        self.rows = {}
        self.fail_save = False
        self.fail_delete = False
        self.requests = []
        self.ready = True

    def check_readiness(self):
        return self.ready

    def request(self, path, token=None, body=None, method=None):
        self.requests.append((path, token, body, method))
        if path == '/auth/v1/user' and token in ('alice', 'bob'):
            return {'id': token, 'email': token + '@example.invalid'}
        if path.startswith('/auth/v1/token'):
            return {'access_token': 'alice', 'expires_in': 3600}
        raise RemoteError('Not authenticated', 401)

    def load(self, token, owner):
        return copy.deepcopy(self.rows.get(owner, (0, {})))

    def save(self, token, owner, revision, value):
        if self.fail_save:
            raise RemoteError('Storage unavailable')
        if self.rows.get(owner, (0,))[0] != revision:
            raise RemoteError('Conflict', 409)
        self.rows[owner] = (revision + 1, copy.deepcopy(value))

    def delete(self, token, owner, revision):
        if self.fail_delete:
            raise RemoteError('Storage unavailable')
        current_revision, _ = self.rows.get(owner, (0, {}))
        if current_revision != revision:
            raise RemoteError('Conflict', 409)
        self.rows.pop(owner, None)


class HostedTests(unittest.TestCase):
    def setUp(self):
        self.server = HostedServer(('127.0.0.1', 0), HostedHandler)
        self.server.public_host = 'traceweave.onrender.com'
        self.server.origin = 'https://traceweave.onrender.com'
        self.server.github_pages_origin = 'https://ixotic27.github.io'
        self.server.metrics_token = 'test-metrics-secret'
        self.server.store = MemoryStore()
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def call(self, path, data=None, user='alice', operation=None, origin=None):
        headers = {'Host': self.server.public_host}
        if user:
            headers['Cookie'] = COOKIE + '=' + user
        if data is not None:
            headers.update({'Content-Type': 'application/json',
                'Origin': origin or self.server.origin,
                'Idempotency-Key': operation or str(uuid.uuid4())})
        elif origin:
            headers['Origin'] = origin
        connection = http.client.HTTPConnection('127.0.0.1', self.server.server_port)
        connection.request('GET' if data is None else 'POST', path,
            None if data is None else json.dumps(data), headers)
        response = connection.getresponse()
        result = (response.status, json.loads(response.read()), dict(response.getheaders()))
        connection.close()
        return result

    def options(self, path, origin='https://ixotic27.github.io'):
        connection = http.client.HTTPConnection('127.0.0.1', self.server.server_port)
        headers = {'Host': self.server.public_host, 'Origin': origin,
                   'Access-Control-Request-Method': 'POST',
                   'Access-Control-Request-Headers': 'Content-Type, Idempotency-Key'}
        connection.request('OPTIONS', path, None, headers)
        response = connection.getresponse()
        headers_dict = dict(response.getheaders())
        status = response.status
        connection.close()
        return status, headers_dict

    def raw_request(self, path, headers):
        connection = http.client.HTTPConnection('127.0.0.1', self.server.server_port)
        connection.request('GET', path, headers=headers)
        response = connection.getresponse()
        result = (response.status, response.read(), dict(response.getheaders()))
        connection.close()
        return result

    def test_liveness_and_readiness_probes_are_separate_and_public(self):
        live = self.call('/healthz', user=None)
        self.assertEqual(live[0], 200)
        self.assertEqual(live[1], {'status': 'ok'})

        ready = self.call('/readyz', user=None)
        self.assertEqual(ready[0], 200)
        self.assertEqual(ready[1], {'status': 'ready'})

        self.server.store.ready = False
        unavailable = self.call('/readyz', user=None)
        self.assertEqual(unavailable[0], 503)
        self.assertEqual(unavailable[1], {'status': 'not_ready'})
        self.assertEqual(self.call('/healthz', user=None)[0], 200)

    def test_store_readiness_checks_both_services_and_caches_result(self):
        store = Store('https://' + 'a' * 20 + '.supabase.co', 'sb_publishable_test')
        store.metrics = OperationalMetrics()
        response = MagicMock()
        response.__enter__.return_value = response
        opener = MagicMock()
        opener.open.return_value = response

        with patch('traceweave.hosted.urllib.request.build_opener', return_value=opener):
            self.assertTrue(store.check_readiness())
            self.assertTrue(store.check_readiness())

        self.assertEqual(opener.open.call_count, 2)
        urls = [call.args[0].full_url for call in opener.open.call_args_list]
        self.assertEqual(urls, [
            store.url + '/auth/v1/health',
            store.url + '/rest/v1/',
        ])
        self.assertTrue(all(call.kwargs['timeout'] == 2 for call in opener.open.call_args_list))
        dependencies = store.metrics.snapshot()['dependencies']
        self.assertEqual(dependencies['supabase_auth']['requests'], 1)
        self.assertEqual(dependencies['supabase_rest']['requests'], 1)

    def test_store_readiness_reports_upstream_unavailable_without_details(self):
        store = Store('https://' + 'a' * 20 + '.supabase.co', 'sb_publishable_test')
        store.metrics = OperationalMetrics()
        opener = MagicMock()
        opener.open.side_effect = urllib.error.URLError('private upstream detail')

        with patch('traceweave.hosted.urllib.request.build_opener', return_value=opener):
            self.assertFalse(store.check_readiness())
            self.assertFalse(store.check_readiness())

        self.assertEqual(opener.open.call_count, 1)
        self.assertEqual(
            store.metrics.snapshot()['dependencies']['supabase_auth']['unavailable'],
            1,
        )

    def test_metrics_endpoint_requires_secret_and_returns_aggregates(self):
        self.assertEqual(self.call('/healthz', user=None)[0], 200)
        denied = self.call('/internal/metrics', user=None)
        self.assertEqual(denied[0], 401)

        response = self.raw_request('/internal/metrics', {
            'Host': self.server.public_host,
            'Authorization': 'Bearer test-metrics-secret',
        })
        self.assertEqual(response[0], 200)
        metrics = json.loads(response[1])
        health = next(
            item for item in metrics['requests']
            if item['route'] == 'healthz' and item['status_class'] == '2xx'
        )
        self.assertGreaterEqual(health['count'], 1)
        self.assertIn('process_memory_bytes', metrics)
        self.assertNotIn('test-metrics-secret', response[1].decode())

    # Checks that unauthenticated users and invalid origins are denied by the hosted API.
    def test_auth_and_origin_boundaries(self):
        self.assertEqual(self.call('/api/state', user=None)[0], 401)
        self.assertFalse(self.call('/api/session', user=None)[1]['authenticated'])
        self.assertEqual(self.call('/api/ingest', {'text': 'x'}, origin='https://evil.invalid')[0], 403)
        response = self.call('/api/auth/login', {'email':'alice@example.invalid','password':'irrelevant'}, user=None)
        self.assertEqual(response[0], 200)
        self.assertIn('HttpOnly', response[2]['Set-Cookie'])
        self.assertIn('Secure', response[2]['Set-Cookie'])
        self.assertNotIn('access_token', response[1])

    # Verifies state isolation, idempotent retries, and restore-from-disk consistency for hosted data.
    def test_round_trip_isolation_and_retry(self):
        data = {'source': 'firewall', 'text': 'src=192.0.2.1 dst=198.51.100.1 action=allow\r\n'}
        operation = str(uuid.uuid4())
        self.assertEqual(self.call('/api/ingest', data, operation=operation)[0], 200)
        self.assertEqual(self.call('/api/ingest', data, operation=operation)[0], 200)
        self.assertEqual(len(self.call('/api/state')[1]['events']), 1)
        self.assertEqual(len(self.call('/api/state', user='bob')[1]['events']), 0)
        self.assertEqual(self.call('/api/ingest', {**data, 'source':'changed'}, operation=operation)[0], 409)
        # Rebuild with no in-memory engine or cache, as after a Render restart.
        stored = self.server.store.rows['alice'][1]
        engine = restore(json.loads(json.dumps(stored)))
        try:
            self.assertEqual(engine.db.execute('SELECT raw FROM events').fetchone()[0], data['text'].encode())
            self.assertEqual(engine.export(reviewed_only=True), [])
            self.assertEqual(snapshot(engine), stored)
        finally:
            engine.close()

    def test_recovery_snapshot_restores_review_history_and_original_bytes(self):
        engine = restore({})
        raw = b'src=192.0.2.31 dst=198.51.100.32 action=deny\r\n'
        try:
            first = engine.ingest('recovery-drill', raw)
            result = engine.approve(
                first['source'],
                first['fingerprint'],
                first['suggested_mapping'],
            )
            self.assertEqual(result['normalized'], 1)
            with engine.db:
                engine.db.execute(
                    'INSERT INTO operations VALUES(?,?,?)',
                    ('recovery-operation', 'request-hash', '{"ok":true}'),
                )

            saved = json.loads(json.dumps(snapshot(engine)))
            restored = restore(saved)
            try:
                self.assertEqual(snapshot(restored), saved)
                recovered = restored.latest()[0]
                self.assertEqual(recovered['status'], 'normalized')
                self.assertEqual(recovered['revision'], 2)
                self.assertEqual(restored.history(recovered['id'])[0]['revision'], 1)
                self.assertEqual(
                    restored.db.execute(
                        'SELECT raw FROM events WHERE id=?',
                        (recovered['id'],),
                    ).fetchone()[0],
                    raw,
                )
                self.assertEqual(restored.verify()['failed'], [])
                self.assertEqual(
                    restored.db.execute('SELECT COUNT(*) FROM audit').fetchone()[0],
                    1,
                )
                self.assertEqual(
                    restored.db.execute('SELECT COUNT(*) FROM operations').fetchone()[0],
                    1,
                )
            finally:
                restored.close()
        finally:
            engine.close()

    # Ensures a storage failure is surfaced as an error and never reports a successful write.
    def test_failed_save_does_not_report_success_or_persist(self):
        self.server.store.fail_save = True
        self.assertEqual(self.call('/api/ingest', {'text':'src=192.0.2.1 dst=198.51.100.1 action=deny'})[0], 503)
        self.assertEqual(self.call('/api/state')[1]['events'], [])

    def test_delete_is_owner_scoped_confirmed_and_idempotent(self):
        data = {'source': 'firewall', 'text': 'src=192.0.2.1 dst=198.51.100.1 action=allow'}
        self.assertEqual(self.call('/api/ingest', data, user='alice')[0], 200)
        self.assertEqual(self.call('/api/ingest', data, user='bob')[0], 200)
        self.assertEqual(
            self.call('/api/workspace/delete', {'confirm': True}, user=None)[0],
            401,
        )

        status, body, _ = self.call('/api/workspace/delete', {}, user='alice')
        self.assertEqual(status, 400)
        self.assertIn('confirm', body['error'].lower())

        status, body, _ = self.call('/api/workspace/delete', {'confirm': True}, user='alice')
        self.assertEqual(status, 200)
        self.assertTrue(body['deleted'])
        alice_state = self.call('/api/state', user='alice')[1]
        self.assertEqual(alice_state['events'], [])
        self.assertEqual(alice_state['contracts'], [])
        self.assertEqual(alice_state['audit'], [])
        self.assertEqual(self.call('/api/verify', user='alice')[1]['records'], 0)
        self.assertEqual(len(self.call('/api/state', user='bob')[1]['events']), 1)

        status, body, _ = self.call('/api/workspace/delete', {'confirm': True}, user='alice')
        self.assertEqual(status, 200)
        self.assertTrue(body['deleted'])

    def test_failed_workspace_delete_preserves_saved_data(self):
        data = {'source': 'firewall', 'text': 'src=192.0.2.1 dst=198.51.100.1 action=allow'}
        self.assertEqual(self.call('/api/ingest', data)[0], 200)
        self.server.store.fail_delete = True

        status, _, _ = self.call('/api/workspace/delete', {'confirm': True})

        self.assertEqual(status, 503)
        self.assertEqual(len(self.call('/api/state')[1]['events']), 1)

    def test_store_delete_uses_expected_revision_and_invalidates_owner_cache(self):
        store = Store.__new__(Store)
        store.cache = OrderedDict([
            ('alice', (4, '{"events": []}')),
            ('bob', (2, '{"events": []}')),
        ])
        store.lock = threading.Lock()
        store.request = Mock(return_value=True)

        store.delete('token', 'alice', 4)

        store.request.assert_called_once_with(
            '/rest/v1/rpc/traceweave_delete',
            'token',
            {'expected_revision': 4},
        )
        self.assertNotIn('alice', store.cache)
        self.assertIn('bob', store.cache)

    def test_store_delete_keeps_cache_when_storage_does_not_confirm(self):
        store = Store.__new__(Store)
        store.cache = OrderedDict([('alice', (4, '{"events": []}'))])
        store.lock = threading.Lock()
        store.request = Mock(return_value=False)

        with self.assertRaisesRegex(RemoteError, "not confirmed"):
            store.delete('token', 'alice', 4)

        self.assertIn('alice', store.cache)

    def test_store_remember_evicts_oldest_and_bounded_entries(self):
        store = Store.__new__(Store)
        store.cache = OrderedDict()
        store.lock = threading.Lock()

        for index in range(10):
            store.remember(f"owner-{index}", index + 1, {"events": [{"id": index}]})

        self.assertEqual(len(store.cache), 8)
        self.assertNotIn("owner-0", store.cache)
        self.assertIn("owner-9", store.cache)
        self.assertIsInstance(store.cache["owner-9"][1], dict)

    def test_store_delete_rejects_invalid_revision_before_remote_call(self):
        store = Store.__new__(Store)
        store.cache = OrderedDict()
        store.lock = threading.Lock()
        store.request = Mock(return_value=True)

        for revision in (None, -1, True):
            with self.subTest(revision=revision):
                with self.assertRaisesRegex(ValueError, "revision"):
                    store.delete('token', 'alice', revision)

        store.request.assert_not_called()

    def test_github_pages_cors_and_cross_origin_auth(self):
        # 1. CORS Preflight OPTIONS for trusted GitHub Pages origin
        status, headers = self.options('/api/events', origin='https://ixotic27.github.io')
        self.assertEqual(status, 204)
        self.assertEqual(headers.get('Access-Control-Allow-Origin'), 'https://ixotic27.github.io')
        self.assertEqual(headers.get('Access-Control-Allow-Credentials'), 'true')
        self.assertIn('POST', headers.get('Access-Control-Allow-Methods', ''))
        self.assertIn('Content-Type', headers.get('Access-Control-Allow-Headers', ''))

        # 2. CORS Preflight OPTIONS for untrusted origin is rejected
        status, headers = self.options('/api/events', origin='https://evil.invalid')
        self.assertEqual(status, 403)

        # 3. Cross-origin GET request receives CORS response headers
        status, body, headers = self.call('/api/session', user=None, origin='https://ixotic27.github.io')
        self.assertEqual(status, 200)
        self.assertFalse(body['authenticated'])
        self.assertEqual(headers.get('Access-Control-Allow-Origin'), 'https://ixotic27.github.io')
        self.assertEqual(headers.get('Access-Control-Allow-Credentials'), 'true')

        # 4. Cross-origin POST login receives SameSite=None cookie and CORS headers
        status, body, headers = self.call('/api/auth/login', {'email': 'alice@example.invalid', 'password': 'irrelevant'},
                                          user=None, origin='https://ixotic27.github.io')
        self.assertEqual(status, 200)
        self.assertEqual(headers.get('Access-Control-Allow-Origin'), 'https://ixotic27.github.io')
        self.assertEqual(headers.get('Access-Control-Allow-Credentials'), 'true')
        self.assertIn('SameSite=None', headers.get('Set-Cookie', ''))
        self.assertIn('Secure', headers.get('Set-Cookie', ''))

    def test_github_pages_origin_must_match_configured_frontend(self):
        status, _ = self.options('/api/session', origin='https://another-user.github.io')
        self.assertEqual(status, 403)

        status, _, _ = self.call(
            '/api/session', user=None, origin='https://another-user.github.io'
        )
        self.assertEqual(status, 403)

    def test_oauth_callback_requires_matching_state_parameter(self):
        for query in (
            'code=authorization-code',
            'code=authorization-code&state=wrong',
            'code=authorization-code&state=expected&state=expected',
        ):
            with self.subTest(query=query):
                self.server.store.requests.clear()
                headers = {
                    'Host': self.server.public_host,
                    'Cookie': (
                        '__Host-traceweave-oauth-state=expected; '
                        '__Host-traceweave-oauth-verifier=verifier'
                    ),
                }
                status, _, response_headers = self.raw_request(
                    '/api/auth/google/callback?' + query, headers
                )
                self.assertEqual(status, 302)
                self.assertIn('auth_error=oauth', response_headers['Location'])
                self.assertFalse(any(
                    path.startswith('/auth/v1/token')
                    for path, _, _, _ in self.server.store.requests
                ))
                self.assertFalse(any(
                    cookie.startswith(COOKIE + '=')
                    and 'Max-Age=0' not in cookie
                    for cookie in response_headers.get('Set-Cookie', '').split(', ')
                ))

    def test_oauth_callback_accepts_exactly_matching_state(self):
        headers = {
            'Host': self.server.public_host,
            'Cookie': (
                '__Host-traceweave-oauth-state=expected; '
                '__Host-traceweave-oauth-verifier=verifier'
            ),
        }
        status, _, response_headers = self.raw_request(
            '/api/auth/google/callback?code=authorization-code&state=expected',
            headers,
        )

        self.assertEqual(status, 302)
        self.assertEqual(response_headers['Location'], '/')
        self.assertTrue(any(
            path.startswith('/auth/v1/token')
            for path, _, _, _ in self.server.store.requests
        ))


if __name__ == '__main__':
    unittest.main()

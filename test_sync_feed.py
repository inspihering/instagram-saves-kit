import importlib.util
import sys
import types
import unittest
from unittest.mock import Mock, patch

# Tests use fake HTTP and Notion clients, so they need no credentials or network.
requests = types.ModuleType('requests')
requests.RequestException = type('RequestException', (Exception,), {})
sys.modules['requests'] = requests
notion = types.ModuleType('notion_client')
notion.Client = object
sys.modules['notion_client'] = notion
spec = importlib.util.spec_from_file_location('sync_under_test', 'sync.py')
sync = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sync)

class Response:
    def __init__(self, status=200, data=None, url='https://www.instagram.com/api/v1/feed/saved/posts/', content_type='application/json'):
        self.status_code = status
        self.data = data
        self.url = url
        self.headers = {'Content-Type': content_type}
        self.text = '<html></html>' if 'html' in content_type else ''
    def json(self):
        if isinstance(self.data, Exception):
            raise self.data
        return self.data

class SavedFeedTests(unittest.TestCase):
    def setUp(self):
        self.sleep = patch.object(sync.time, 'sleep').start()
        self.addCleanup(patch.stopall)
        self.session = Mock()

    def test_valid_saved_feed_is_returned(self):
        self.session.get.return_value = Response(data={'items': [{'id': '123'}], 'more_available': False})
        self.assertEqual(sync.fetch_saved_posts(self.session), [{'id': '123'}])

    def test_html_response_is_retried_and_actionable(self):
        self.session.get.return_value = Response(data=ValueError('sensitive body'), content_type='text/html; charset=utf-8')
        with self.assertRaisesRegex(RuntimeError, 'session may have expired') as err:
            sync.fetch_saved_posts(self.session)
        self.assertEqual(self.session.get.call_count, 3)
        self.assertNotIn('sensitive body', str(err.exception))

    def test_login_redirect_fails_without_retry(self):
        self.session.get.return_value = Response(url='https://www.instagram.com/accounts/login/?next=private')
        with self.assertRaisesRegex(RuntimeError, 'session or requested verification'):
            sync.fetch_saved_posts(self.session)
        self.assertEqual(self.session.get.call_count, 1)

    def test_transient_rate_limit_recovers(self):
        self.session.get.side_effect = [Response(status=429), Response(data={'items': [], 'more_available': False})]
        self.assertEqual(sync.fetch_saved_posts(self.session), [])
        self.assertEqual(self.session.get.call_count, 2)

    def test_html_web_feed_falls_back_to_mobile_and_paginates(self):
        self.session.get.return_value = Response(data=ValueError('HTML'), content_type='text/html')
        mobile = Mock()
        mobile.get.side_effect = [
            Response(data={'items': [{'id': '1'}], 'more_available': True, 'next_max_id': 'next'}),
            Response(data={'items': [{'id': '2'}], 'more_available': False}),
        ]
        self.assertEqual(sync.fetch_saved_posts(self.session, mobile_session=mobile), [{'id': '1'}, {'id': '2'}])
        self.assertEqual(self.session.get.call_count, 3)
        self.assertEqual(mobile.get.call_count, 2)
        self.assertTrue(mobile.get.call_args_list[0].args[0].startswith('https://i.instagram.com/'))

    def test_http_failure_does_not_become_successful_empty_sync(self):
        self.session.get.return_value = Response(status=404)
        with self.assertRaisesRegex(RuntimeError, 'HTTP 404'):
            sync.fetch_saved_posts(self.session)

    def test_login_required_json_is_actionable(self):
        self.session.get.return_value = Response(data={'message': 'login_required'})
        with self.assertRaisesRegex(RuntimeError, 'requires login or verification'):
            sync.fetch_saved_posts(self.session)

    def test_unexpected_json_is_not_treated_as_empty_feed(self):
        self.session.get.return_value = Response(data={'status': 'ok'})
        with self.assertRaisesRegex(RuntimeError, 'unexpected JSON'):
            sync.fetch_saved_posts(self.session)

if __name__ == '__main__':
    unittest.main()

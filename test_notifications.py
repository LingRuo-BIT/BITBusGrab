"""通知链路离线验证，不连接真实 Webhook 或 SMTP。"""
import unittest
from unittest.mock import Mock, patch

import requests

from inform import NotificationManager, WeChatWorkNotification, _notification_worker

WEBHOOK = 'https://example.com/webhook?key=private-test-key'


class NotificationTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(patch.stopall)
        patch('requests.sessions.Session.request', side_effect=AssertionError('Real HTTP forbidden')).start()
        self.service = WeChatWorkNotification({'webhook_url': WEBHOOK})

    def test_wechat_success_and_business_http_or_invalid_responses_are_logged(self):
        cases = [(200, {'errcode': 0}, True, '发送成功'),
                 (200, {'errcode': 93000, 'errmsg': 'invalid key private-test-key ' + WEBHOOK}, False, 'errcode=93000'),
                 (503, {'errcode': 0}, False, 'HTTP=503'),
                 (200, ValueError('private response'), False, '不是合法 JSON'),
                 (200, [], False, '响应格式异常')]
        for status, result, expected, message in cases:
            with self.subTest(status=status, result=result):
                response = Mock(status_code=status)
                if isinstance(result, Exception):
                    response.json.side_effect = result
                else:
                    response.json.return_value = result
                with patch('inform.requests.post', return_value=response) as post, self.assertLogs('inform', level='INFO') as logs:
                    self.assertEqual(self.service.send('test title', 'test body'), expected)
                output = '\n'.join(logs.output)
                self.assertIn(message, output)
                self.assertNotIn('private-test-key', output)
                self.assertNotIn(WEBHOOK, output)
                post.assert_called_once_with(WEBHOOK, json={'msgtype': 'markdown', 'markdown': {
                    'content': '**test title**\n\ntest body'}}, timeout=5)

    def test_wechat_timeout_or_connection_failure_is_visible_without_webhook_secret(self):
        for error in (requests.Timeout(WEBHOOK), requests.ConnectionError(WEBHOOK)):
            with self.subTest(error=type(error).__name__), patch('inform.requests.post', side_effect=error), \
                    self.assertLogs('inform', level='ERROR') as logs:
                self.assertFalse(self.service.send('test', 'body'))
            self.assertIn(type(error).__name__, str(logs.output))
            self.assertNotIn('private-test-key', str(logs.output))

    def test_disabled_notifications_and_missing_webhook_are_visible(self):
        with self.assertLogs('inform', level='WARNING') as logs:
            NotificationManager({}).send_notification('test', 'body')
        self.assertIn('通知跳过', str(logs.output))
        with patch('inform._notification_queue') as queue, self.assertLogs('inform', level='INFO') as logs:
            NotificationManager({'notification_methods': ['wechat_work']}).send_notification('test', 'body')
        self.assertIn('通知入队', str(logs.output))
        service, title, message = queue.put.call_args.args[0]
        with self.assertLogs('inform', level='ERROR') as logs:
            self.assertFalse(service.send(title, message))
        self.assertIn('Webhook URL 未配置', str(logs.output))

    def test_worker_logs_start_result_duration_and_survives_failure(self):
        service = Mock()
        service.send.side_effect = [False, RuntimeError(WEBHOOK), True]
        queue = Mock()
        queue.get.side_effect = [(service, 'test', 'body')] * 3 + [StopIteration]
        with patch('inform._notification_queue', queue), self.assertLogs('inform', level='INFO') as logs:
            with self.assertRaises(StopIteration):
                _notification_worker()
        output = '\n'.join(logs.output)
        for expected in ('通知开始', 'success=False', 'success=True', 'RuntimeError', 'elapsed_ms='):
            self.assertIn(expected, output)
        self.assertNotIn('private-test-key', output)
        self.assertEqual(queue.task_done.call_count, 3)

import io
import sys
import unittest
from pathlib import Path
from unittest.mock import patch, MagicMock
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from rich.console import Console
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
import questionary
import cus_ui as ui
import subswitch as s

class CliUiTests(unittest.TestCase):
    def rows(self):
        return [{'id': 'one', 'selected': True, 'usage': {'status': 'cached', 'windows': [
            {'name': 'Current session', 'used_percent': 70}, {'name': 'Current week (all models)', 'used_percent': 14}]}},
            {'id': 'two', 'selected': False, 'usage': {'status': 'unsupported', 'windows': []}}]

    def test_list_prints_and_returns_without_alternate_screen(self):
        output = io.StringIO()
        ui.render_list(self.rows(), Console(file=output, width=100, force_terminal=True))
        text = output.getvalue()
        self.assertIn('70%', text)
        self.assertIn('14%', text)
        self.assertNotIn('?1049', text)
        self.assertNotIn('resets', text)

    def test_inline_prompt_arrow_enter_new_and_cancel(self):
        original = questionary.select
        for keys, expected in [('\x1b[B\r', 'two'), ('\x1b[B\x1b[B\r', 'new'), ('\x1b', None)]:
            with create_pipe_input() as pipe:
                def factory(*args, **kwargs):
                    prompt = original(*args, **kwargs, input=pipe, output=DummyOutput())
                    self.assertFalse(prompt.application.full_screen)
                    return prompt
                with patch.object(questionary, 'select', side_effect=factory):
                    pipe.send_text(keys)
                    self.assertEqual(ui.select_provider(self.rows()), expected)

    def test_default_rows_never_launch_usage_process(self):
        providers = {'one': {'kind': 'official'}}
        with patch.object(s, 'cached_usage', return_value={'status': 'missing', 'windows': []}), patch.object(s, 'provider_usage') as live:
            rows = s.provider_rows(providers)
        live.assert_not_called()
        self.assertEqual(rows[0]['usage']['status'], 'missing')

    def test_refresh_explicitly_queries(self):
        import tempfile
        with tempfile.TemporaryDirectory() as root, patch.object(s, 'ROOT', Path(root)), \
             patch.object(s, 'provider_usage', return_value={'status': 'fresh', 'windows': []}) as live:
            s.provider_rows({'one': {'kind': 'official'}}, refresh=True)
        live.assert_called_once_with('one', {'kind': 'official'}, True)

    def test_cached_stale_is_visible(self):
        with patch.object(s, 'read', return_value={'identity': 'same', 'windows': [{'name': 'Current session', 'used_percent': 10}], 'fetched_at': 1}), patch.object(s, 'usage_identity', return_value='same'):
            cached = s.cached_usage('one', {'kind': 'official'})
        self.assertEqual(cached['status'], 'stale')
        self.assertIn('旧数据', ui.compact_usage(cached))

    def test_countdown_timezone_and_stale_window(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        query = datetime(2026, 11, 17, 17, 10, tzinfo=ZoneInfo('Asia/Shanghai'))
        window = {'reset_text': 'resets Nov 17 at 7:40pm (Asia/Shanghai)'}
        self.assertEqual(ui.reset_countdown(window, query.timestamp(), query), '2时30分')
        later = datetime(2026, 11, 18, 17, 10, tzinfo=ZoneInfo('Asia/Shanghai'))
        self.assertEqual(ui.reset_countdown(window, query.timestamp(), later), '待刷新')
        self.assertEqual(ui.reset_countdown({}, query.timestamp(), query), '—')

    def test_countdown_year_rollover_and_time_only(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        query = datetime(2026, 12, 31, 23, 0, tzinfo=ZoneInfo('Asia/Shanghai'))
        self.assertEqual(ui.reset_countdown({'reset_text': 'resets Jan 1 at 1am (Asia/Shanghai)'}, query.timestamp(), query), '2小时')
        self.assertEqual(ui.reset_countdown({'reset_text': 'resets 1am (Asia/Shanghai)'}, query.timestamp(), query), '2小时')
        self.assertEqual(ui.reset_countdown({'reset_text': 'resets unknown format'}, query.timestamp(), query), 'unknown format')

    def test_list_and_selector_include_reset_time(self):
        rows = self.rows()
        rows[0]['usage']['windows'][0]['reset_text'] = 'resets Nov 17 at 7:40pm (Asia/Shanghai)'
        with patch.object(ui, 'reset_countdown', return_value='2时30分'):
            summary = ui.compact_usage(rows[0]['usage'])
            output = io.StringIO()
            ui.render_list(rows, Console(file=output, width=100, force_terminal=False))
        self.assertIn('↻2时30分', summary)
        self.assertIn('↻2时30分', output.getvalue())
        self.assertIn('5小时窗口', output.getvalue())
        self.assertIn('7天窗口', output.getvalue())

    def test_list_table_has_aggregate_row(self):
        aggregate = {'accounts_total': 2, 'accounts_with_data': 1, 'includes_stale': False, 'weighting': 'equal',
                     'missing_accounts': [{'id': 'two', 'status': 'error', 'error': 'timeout'}],
                     'windows': [{'name': 'Current session', 'avg_used_percent': 25, 'remaining_percent': 75, 'accounts': 1,
                                  'accounts_total': 2, 'includes_stale': False, 'without_window': [], 'unparsed_resets': [],
                                  'earliest_reset': {'id': 'one', 'reset_text': 'resets 1am (Asia/Shanghai)', 'fetched_at': 1},
                                  'details': [{'id': 'one', 'used_percent': 25}]},
                                 {'name': 'Current week (Sonnet only)', 'avg_used_percent': 80, 'remaining_percent': 20, 'accounts': 1,
                                  'accounts_total': 2, 'includes_stale': False, 'without_window': [], 'earliest_reset': None,
                                  'unparsed_resets': [], 'details': [{'id': 'one', 'used_percent': 80}]}]}
        output = io.StringIO()
        with patch.object(ui, 'reset_countdown', return_value='2小时'):
            ui.render_list(self.rows(), Console(file=output, width=140, force_terminal=False), aggregate=aggregate)
        text = output.getvalue()
        self.assertIn('官方合计', text)
        self.assertIn('25% ↻2小时', text)
        self.assertIn('1/2 账号', text)
        self.assertIn('Current week (Sonnet only)', text)
        self.assertIn('two 查询超时', text)

if __name__ == '__main__':
    unittest.main()

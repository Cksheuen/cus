"""Inline CLI components: Rich tables and a Questionary selection prompt."""


def primary_windows(usage):
    windows = usage.get('windows', [])
    return [next((w for w in windows if w['name'] == name), None)
            for name in ('Current session', 'Current week (all models)')]


def bar(window, width=10):
    if window is None:
        return '—'
    percent = window['used_percent']
    filled = min(width, max(0, round(percent * width / 100)))
    return '━' * filled + '─' * (width - filled) + f' {percent:g}%'


def reset_at(window, fetched_at=None, now=None):
    """Resolve the year/day against query time, never against stale cache display time. None when not parseable."""
    import re
    from datetime import datetime, timedelta, timezone
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    raw = window.get('reset_text') if window else None
    match = re.fullmatch(r'resets (?:(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) (\d{1,2}) at )?(\d{1,2})(?::(\d{2}))?(am|pm) \(([^)]+)\)', raw or '')
    if not match:
        return None
    try:
        zone = ZoneInfo(match[6])
        current = now or datetime.now(timezone.utc)
        reference = datetime.fromtimestamp(fetched_at, zone) if fetched_at is not None else current.astimezone(zone)
        hour = int(match[3])
        if not 1 <= hour <= 12:
            raise ValueError('invalid hour')
        hour = hour % 12 + (12 if match[5] == 'pm' else 0)
        minute = int(match[4] or 0)
        if match[1]:
            month = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'].index(match[1]) + 1
            candidates = []
            for year in (reference.year - 1, reference.year, reference.year + 1):
                try:
                    candidates.append(datetime(year, month, int(match[2]), hour, minute, tzinfo=zone))
                except ValueError:
                    pass
            return min(candidates, key=lambda value: abs((value - reference).total_seconds()))
        target = reference.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if target < reference - timedelta(minutes=1):
            target += timedelta(days=1)
        return target
    except (ValueError, OverflowError, ZoneInfoNotFoundError):
        return None


def reset_countdown(window, fetched_at=None, now=None):
    import math
    from datetime import datetime, timezone
    raw = window.get('reset_text') if window else None
    if not raw:
        return '—'
    target = reset_at(window, fetched_at, now)
    if target is None:
        return raw.removeprefix('resets ')
    remaining = (target - (now or datetime.now(timezone.utc))).total_seconds()
    if remaining <= 0:
        return '待刷新'
    minutes = math.ceil(remaining / 60)
    days, minutes = divmod(minutes, 1440)
    hours, minutes = divmod(minutes, 60)
    if days:
        return f'{days}天{hours}时' if hours else f'{days}天'
    if hours:
        return f'{hours}时{minutes}分' if minutes else f'{hours}小时'
    return f'{minutes}分'


def window_summary(window, usage):
    if window is None:
        return '—'
    return f"{bar(window, 6)} ↻{reset_countdown(window, usage.get('fetched_at'))}"


def compact_usage(usage):
    if usage.get('status') == 'unsupported':
        return '—'
    if usage.get('status') == 'missing':
        return '未查询'
    if usage.get('status') == 'error':
        return '查询超时' if usage.get('error') == 'timeout' else '查询失败'
    current, week = primary_windows(usage)
    return f'5小时 {window_summary(current, usage)}  7天 {window_summary(week, usage)}' + (' 旧数据' if usage.get('status') == 'stale' else '')


WINDOW_LABELS = {'Current session': '5小时窗口', 'Current week (all models)': '7天窗口'}


def aggregate_window_summary(window):
    """Average bar plus the earliest reset among the accounts that reported this window."""
    if window is None:
        return '—'
    earliest = window['earliest_reset']
    reset = reset_countdown(earliest, earliest['fetched_at']) if earliest else (window['unparsed_resets'][0]['reset_text'].removeprefix('resets ') if window['unparsed_resets'] else '—')
    return f"{bar({'used_percent': window['avg_used_percent']}, 6)} ↻{reset}"


def aggregate_lines(aggregate):
    lines = [f"官方合计（{aggregate['accounts_with_data']}/{aggregate['accounts_total']} 个账号有额度数据，" + ('等权平均' if aggregate['weighting'] == 'equal' else '加权平均') + '）'
             + (' 含旧数据' if aggregate['includes_stale'] else '')]
    for window in aggregate['windows']:
        earliest = window['earliest_reset']
        lines.append(f"  {WINDOW_LABELS.get(window['name'], window['name'])}  {aggregate_window_summary(window)}"
                     f"  剩余 {window['remaining_percent']:g}%  {window['accounts']}/{window['accounts_total']} 账号"
                     + (f"  最早重置 {earliest['id']}" if earliest else '') + (' 含旧数据' if window['includes_stale'] else ''))
        lines.append('    ' + ' · '.join(f"{d['id']} {d['used_percent']:g}%" for d in window['details'])
                     + (f"（无此窗口：{'、'.join(window['without_window'])}）" if window['without_window'] else ''))
    if aggregate['missing_accounts']:
        lines.append('  缺数据（不计入平均）：' + '、'.join(
            f"{m['id']} {({'missing': '未查询', 'error': '查询超时' if m.get('error') == 'timeout' else '查询失败'}).get(m['status'], m['status'])}"
            for m in aggregate['missing_accounts']))
    if not aggregate['windows']:
        lines.append('  没有可用的官方账号额度数据' + ('' if aggregate['accounts_total'] else '（无已登录官方账号）'))
    return lines


def render_list(rows, console=None, aggregate=None):
    from rich.console import Console
    from rich.table import Table
    from rich.text import Text
    console = console or Console()
    table = Table(box=None, padding=(0, 1), collapse_padding=True)
    for label in ('', 'Provider', '5小时窗口', '7天窗口', ''):
        table.add_column(label, no_wrap=True)
    for row in rows:
        usage = row['usage']
        current, week = primary_windows(usage)
        def progress(window):
            percent = window['used_percent'] if window else 0
            return Text(window_summary(window, usage), style='red' if percent >= 95 else 'yellow' if percent >= 80 else 'green')
        state = {'fresh': '', 'cached': '缓存', 'stale': '旧数据', 'missing': '未查询',
                 'unsupported': '', 'error': '查询失败'}.get(usage['status'], '')
        table.add_row('●' if row.get('selected') else '', Text(row['id']), progress(current), progress(week), state)
    if aggregate and aggregate['accounts_total']:
        def total(name):
            window = next((w for w in aggregate['windows'] if w['name'] == name), None)
            percent = window['avg_used_percent'] if window else 0
            return Text(aggregate_window_summary(window), style='red' if percent >= 95 else 'yellow' if percent >= 80 else 'green')
        table.add_row('Σ', Text('官方合计', style='bold'), total('Current session'), total('Current week (all models)'),
                      f"{aggregate['accounts_with_data']}/{aggregate['accounts_total']} 账号" + (' 含旧数据' if aggregate['includes_stale'] else ''))
    console.print(table)
    if aggregate and aggregate['accounts_total']:
        for line in aggregate_lines(aggregate)[1:]:
            console.print(Text(line, style='dim'))
    console.print('[dim]已用百分比 · ↻ 距重置（— 未提供） · cus list --refresh 刷新[/dim]')


def select_provider(rows, new_label='＋ new — 添加官方账号'):
    import questionary
    choices = [questionary.Choice(
        title=f"{'●' if row.get('selected') else ' '} {row['id']}  {row.get('detail') or compact_usage(row['usage'])}",
        value=row['id']) for row in rows]
    choices.append(questionary.Choice(new_label, value='new'))
    prompt = questionary.select('选择 Provider', choices=choices,
        default=next((row['id'] for row in rows if row.get('selected')), None),
        instruction='↑↓ 移动 · Enter 确认 · Esc / Ctrl+C 取消', use_shortcuts=False)
    # Questionary's normal selection is inline, not a full-screen application.
    @prompt.application.key_bindings.add('escape', eager=True)
    def cancel(event):
        event.app.exit(result=None)
    return prompt.ask()

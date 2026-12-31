#!/usr/bin/env python3
"""kitty 側邊欄：列出 Claude Code session，點一下跳到該視窗。

用法（由 keymaps.conf 呼叫）：
  claude_sidebar.py --toggle   在目前的 OS 視窗右側開啟或關閉
  claude_sidebar.py            側邊欄本體
只讀取 Claude Code 的檔案，不會修改。
"""
import glob
import json
import os
import re
import select
import shutil
import signal
import subprocess
import sys
import termios
import time
import tty
import unicodedata

HOME = os.path.expanduser('~')
CLAUDE_DIR = os.environ.get('CLAUDE_SIDEBAR_DIR') or os.path.join(HOME, '.claude')
KITTEN = shutil.which('kitten') or '/Applications/kitty.app/Contents/MacOS/kitten'
WIDTH = 48
REFRESH = 2.0
MAX_SKILLS = 6
MAX_PROCS = 15

RESET, BOLD, DIM = '\x1b[0m', '\x1b[1m', '\x1b[2m'
SELECTED = '\x1b[48;2;58;62;70m'
ORANGE, BLUE, GREEN, PURPLE, RED, GRAY = (
    '\x1b[38;2;%sm' % c for c in ('255;159;67', '90;160;255', '87;217;120',
                                  '185;130;255', '255;95;95', '140;145;155'))
# 狀態、顏色和排序都照 iTerm2 的 Session Status：需要你處理的排最上面
STATUS = {  # 圓點顏色, 文字顏色, 文字
    'blocked': (BLUE, BLUE, '等你回答'),
    'done': (GREEN, GREEN, '完成'),
    'error': (RED, RED, '失敗'),
    'working': (ORANGE, ORANGE, '執行中'),
    'background': (PURPLE, PURPLE, '背景執行中'),
    'idle': (GREEN, GRAY, '閒置'),
}
ORDER = list(STATUS)
# Claude Code session 檔的用詞 → 上面的狀態
ALIASES = {'busy': 'working', 'waiting': 'blocked', 'shell': 'background'}
SHELLS = {'sh', 'bash', 'zsh', 'fish', 'dash'}
RUNNERS = {'node', 'bun', 'deno', 'python', 'python3', 'ruby', 'php'}


# ── kitty 遠端控制 ───────────────────────────────────

def kitten(*args):
    fds = ()
    listen = os.environ.get('KITTY_LISTEN_ON', '')
    if listen.startswith('fd:'):
        fds = (int(listen[3:]),)
    try:
        r = subprocess.run([KITTEN, '@', *args], stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           pass_fds=fds, timeout=5)
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, str(e)
    if r.returncode:
        return False, r.stderr.decode('utf-8', 'replace').strip()
    return True, r.stdout.decode('utf-8', 'replace')


def kitty_windows():
    """[(os_window, tab, window)]；失敗時回傳 None。"""
    ok, out = kitten('ls')
    if not ok:
        return None
    try:
        return [(o, t, w) for o in json.loads(out) for t in o['tabs'] for w in t['windows']]
    except (ValueError, KeyError):
        return None


def toggle():
    wins = kitty_windows()
    if wins is None:
        sys.exit('無法控制 kitty')
    here = next((o['id'] for o, _, _ in wins if o.get('is_focused')), None)
    # dock 可能在每個分頁都列出一次，所以用 set 去重
    mine = {w['id'] for o, _, w in wins
            if 'claude_sidebar' in w.get('user_vars', {}) and here in (None, o['id'])}
    if mine:
        for i in mine:
            kitten('close-window', '--match', 'id:%d' % i)
        return
    extra = []
    if os.environ.get('CLAUDE_SIDEBAR_DIR'):
        extra = ['--env', 'CLAUDE_SIDEBAR_DIR=' + CLAUDE_DIR]
    ok, err = kitten('launch', '--type=os-window-dock', '--dock-edge=right',
                     '--dock-size=%d' % WIDTH, '--keep-focus',
                     '--allow-remote-control', '--var', 'claude_sidebar=1',
                     '--title', 'Claude Sessions', *extra,
                     sys.executable, os.path.abspath(__file__))
    if not ok:
        sys.exit(err)


# ── 收集資料 ─────────────────────────────────────────

def read_sessions():
    out = []
    for path in glob.glob(os.path.join(CLAUDE_DIR, 'sessions', '*.json')):
        try:
            with open(path) as f:
                s = json.load(f)
            os.kill(int(s['pid']), 0)
        except PermissionError:
            pass
        except (OSError, ValueError, KeyError, TypeError):
            continue
        out.append(s)
    return sorted(out, key=lambda s: s.get('startedAt', 0))


class Transcripts:
    """逐段讀 transcript，只解析新增的部分。"""

    def __init__(self):
        self.state = {}

    def get(self, sid):
        st = self.state.setdefault(sid, {'path': None, 'pos': 0, 'skills': [], 'text': '', 'tool': ''})
        if not st['path']:
            hits = glob.glob(os.path.join(CLAUDE_DIR, 'projects', '*', glob.escape(sid) + '.jsonl'))
            if not hits:
                return st
            st['path'] = hits[0]
        try:
            with open(st['path'], 'rb') as f:
                f.seek(st['pos'])
                for line in f:
                    if not line.endswith(b'\n'):
                        break  # 還沒寫完，下次再讀
                    st['pos'] += len(line)
                    if b'"assistant"' in line:
                        self._parse(line, st)
        except OSError:
            st['path'] = None
        return st

    @staticmethod
    def _parse(line, st):
        try:
            d = json.loads(line)
            content = d['message']['content']
        except (ValueError, KeyError, TypeError):
            return
        if d.get('type') != 'assistant' or d.get('isSidechain') or not isinstance(content, list):
            return
        for b in content:
            if b.get('type') == 'text' and b.get('text', '').strip():
                st['text'] = ' '.join(b['text'].split())[:200]
            elif b.get('type') == 'tool_use':
                args = b.get('input') or {}
                what = args.get('description') or args.get('command') or args.get('file_path') or ''
                st['tool'] = b.get('name', '') + (': ' + ' '.join(str(what).split())[:200] if what else '')
                name = args.get('skill') if b.get('name') == 'Skill' else None
                if name:
                    if name in st['skills']:
                        st['skills'].remove(name)
                    st['skills'].insert(0, name)  # 最近用的排前面


class Unseen:
    """記住「做完了但你還沒看」的 session。"""

    def __init__(self):
        self.last, self.done = {}, set()

    def update(self, sid, status, current):
        if status == 'idle' and self.last.get(sid) == 'working':
            self.done.add(sid)
        if current or status != 'idle':
            self.done.discard(sid)
        self.last[sid] = status
        return 'done' if sid in self.done else status


def run(*cmd):
    try:
        return subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, timeout=5).stdout.decode('utf-8', 'replace')
    except (OSError, subprocess.TimeoutExpired):
        return ''


def listening_ports():
    ports, pid = {}, None
    for line in run('/usr/sbin/lsof', '-nP', '-iTCP', '-sTCP:LISTEN', '-Fpn').splitlines():
        if line[:1] == 'p':
            pid = int(line[1:])
        elif line[:1] == 'n' and pid:
            port = line.rsplit(':', 1)[-1]
            if port.isdigit():
                ports.setdefault(pid, set()).add(int(port))
    return ports


def label(cmd):
    """node /x/node_modules/.bin/vite --port 1 → vite --port 1"""
    parts = cmd.split()
    if not parts:
        return ''
    name = os.path.basename(parts[0]).lstrip('-')
    if name in SHELLS and '-c' in parts[1:3]:
        return name  # 後面是 Claude 包的一長串指令，不顯示
    if name.lower() in RUNNERS and len(parts) > 1 and not parts[1].startswith('-'):
        m = re.search(r'node_modules/(?!\.bin/)((?:@[^/]+/)?[^/]+)/', parts[1])
        name = m.group(1) if m else os.path.basename(parts[1])
    return ' '.join([name] + parts[2 if name != os.path.basename(parts[0]) else 1:])


def mcp_name(cmd):
    """npm exec @playwright/mcp@latest → playwright"""
    for part in cmd.split():
        if 'mcp' not in part.lower():
            continue
        part = re.sub(r'(?<=.)@[^/@]*$', '', part)  # 去掉 @latest 之類的版本
        scope, _, base = part.rpartition('/')
        if base.lower() in ('mcp', 'mcp-server', 'server') and scope:
            base = os.path.basename(scope).lstrip('@')
        elif 'mcp' not in base.lower():  # linear-mcp/dist/index.js → linear-mcp
            base = next(x for x in reversed(part.split('/')) if 'mcp' in x.lower())
        return re.sub(r'^mcp-(server-)?|-mcp(-server)?$', '', os.path.splitext(base)[0]) or base
    return label(cmd)


def session_processes(sessions):
    """每個 session 的程序樹：{pid: {'tree': [...], 'tools': 數量}}

    tree 的每一列是 (樹枝, pid, 名稱, ports, cpu, 記憶體 KB)；pid 為 None 是說明列。
    Claude Code 會在它開的程序的環境變數放 CLAUDE_CODE_SESSION_ID，
    所以放到背景、已脫離父程序的 dev server 也找得到，直接掛在 claude 下面。
    """
    procs, children = {}, {}
    for line in run('/bin/ps', '-axww', '-o', 'pid=,ppid=,pcpu=,rss=,command=').splitlines():
        p = line.split(None, 4)
        if len(p) == 5 and '<defunct>' not in p[4]:
            pid, ppid = int(p[0]), int(p[1])
            procs[pid] = (ppid, float(p[2].replace(',', '.')), int(p[3]), p[4])
            children.setdefault(ppid, []).append(pid)
    sids = {s.get('sessionId'): int(s['pid']) for s in sessions}
    owner = {}
    for line in run('/bin/ps', '-Eaxww', '-o', 'pid=,command=').splitlines():
        m = re.search(r'\bCLAUDE_CODE_SESSION_ID=([\w-]+)', line)
        if m and m.group(1) in sids:
            owner[int(line.split(None, 1)[0])] = sids[m.group(1)]

    roots = set(sids.values())
    ports = listening_ports()
    result = {}
    for root in roots:
        if root not in procs:
            continue
        tools, mcp = [], []
        for c in children.get(root, ()):
            if 'shell-snapshots' in procs[c][3]:
                tools.append(c)
            elif 'mcp' in procs[c][3].lower():
                mcp.append(c)
            # 其他直接子程序（statusline、caffeinate）是 Claude 自己用的，不列
        below, stack = set(), [root]
        while stack:
            kids = children.get(stack.pop(), ())
            below.update(kids)
            stack.extend(kids)
        for pid, own in owner.items():
            # 已脫離 claude 的程序：只取最上層，子程序由樹帶出來
            if own == root and pid in procs and pid not in below and pid not in roots \
                    and owner.get(procs[pid][0]) != root and 'mcp' not in procs[pid][3].lower():
                tools.append(pid)

        tree = []

        def walk(pid, branch, rest):
            _, cpu, rss, cmd = procs[pid]
            # claude 自己開的 port 是內部用的，不標
            shown = () if pid == root else ports.get(pid, ())
            tree.append((branch, pid, label(cmd), sorted(shown), cpu, rss))
            kids = sorted(tools) if pid == root else \
                sorted(c for c in children.get(pid, ()) if c not in roots)
            extra = pid == root and mcp
            for i, c in enumerate(kids):
                last = i == len(kids) - 1 and not extra
                walk(c, rest + ('└─ ' if last else '├─ '), rest + ('   ' if last else '│  '))
            if extra:
                tree.append((rest + '└─ ', None, 'MCP server', [], 0, 0))
                for i, c in enumerate(sorted(mcp)):
                    group, todo = [], [c]  # npm 外殼和實際的 node 合併成一列
                    while todo:
                        group.append(todo.pop())
                        todo.extend(children.get(group[-1], ()))
                    tree.append((rest + '   ' + ('└─ ' if i == len(mcp) - 1 else '├─ '), c,
                                 mcp_name(procs[c][3]), [],
                                 sum(procs[x][1] for x in group), sum(procs[x][2] for x in group)))

        walk(root, '', '')
        result[root] = {'tree': tree, 'tools': len(tools)}
    return result


def collect(transcripts, unseen):
    sessions = read_sessions()
    wins = kitty_windows()
    by_pid = {}
    for o, t, w in wins or ():
        index = [x['id'] for x in o['tabs']].index(t['id']) + 1
        current = bool(o.get('is_active') and t.get('is_active') and w.get('is_active'))
        for p in w.get('foreground_processes', ()):
            by_pid[p['pid']] = (w, index, current)
    procs = session_processes(sessions)
    rows = []
    for s in sessions:
        pid, sid = int(s['pid']), s.get('sessionId', '')
        win, tab, current = by_pid.get(pid, (None, None, False))
        log, mine = transcripts.get(sid), procs.get(pid, {'tree': [], 'tools': 0})
        status = ALIASES.get(s.get('status'), s.get('status') or 'idle')
        status = unseen.update(sid, status, current)
        # kitty 收到的 OSC 7501 回報比較細，有需要注意的狀態就優先採用
        reports = {x.get('state'): x for x in (win or {}).get('program_status') or () if isinstance(x, dict)}
        status = next((x for x in ('blocked', 'error', 'done') if x in reports), status)
        if status == 'idle' and mine['tools']:
            status = 'background'
        detail = {'blocked': log['tool'], 'working': log['tool'], 'done': log['text'],
                  'background': '%d 個背景程序' % mine['tools']}.get(status, '')
        detail = (reports.get(status) or {}).get('msg') or detail
        rows.append({
            'name': s.get('name') or os.path.basename(s.get('cwd', '')) or str(pid),
            'cwd': s.get('cwd', ''), 'status': status, 'detail': detail,
            'since': s.get('statusUpdatedAt') or s.get('updatedAt') or 0,
            'sid': sid, 'window': win['id'] if win else None, 'tab': tab, 'current': current,
            'skills': list(log['skills']), 'tree': mine['tree'],
        })
    rows.sort(key=lambda r: ORDER.index(r['status']) if r['status'] in ORDER else len(ORDER))
    return rows, wins is not None


# ── 畫面 ─────────────────────────────────────────────

def width(ch):
    if unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in 'WF' else 1


def fit(text, cols):
    text = ''.join(c if c.isprintable() else ' ' for c in text)
    if sum(map(width, text)) <= cols:
        return text
    out, used = '', 0
    for ch in text:
        if used + width(ch) > cols - 1:
            break
        out += ch
        used += width(ch)
    return out + '…'


def size(kb):
    return '%.1fG' % (kb / 1048576) if kb >= 1048576 else '%dM' % (kb // 1024)


class Folds:
    """記住哪些節點收起來了；存檔，重開側邊欄後還在。"""
    PATH = os.path.join(os.environ.get('XDG_CACHE_HOME') or os.path.join(HOME, '.cache'),
                        'claude-sidebar-folds.json')

    def __init__(self):
        try:
            with open(self.PATH) as f:
                self.keys = set(json.load(f))
        except (OSError, ValueError, TypeError):
            self.keys = set()

    def __contains__(self, key):
        return key in self.keys

    def toggle(self, key, live):
        self.keys ^= {key}
        # 順便清掉已結束的 session
        self.keys = {k for k in self.keys if k.split('/')[0] in live}
        try:
            os.makedirs(os.path.dirname(self.PATH), exist_ok=True)
            with open(self.PATH, 'w') as f:
                json.dump(sorted(self.keys), f)
        except OSError:
            pass


def ago(ms):
    s = max(0, int(time.time() - ms / 1000))
    if s < 60:
        return '%d秒' % s
    if s < 3600:
        return '%d分' % (s // 60)
    return '%d時' % (s // 3600) if s < 86400 else '%d天' % (s // 86400)


def build(rows, connected, cols, folds=()):
    """回傳 [(文字, 視窗 id 或 None, 開合的 key 或 None, 可觸發開合的最右欄)]"""
    inner = max(12, cols - 1)
    title = 'Session Status'
    lines = [(' ' * ((inner - len(title)) // 2) + BOLD + title + RESET, None, None, 0),
             (GRAY + '─' * inner + RESET, None, None, 0)]
    if not connected:
        lines.append((RED + fit('無法連到 kitty，點擊無效', inner) + RESET, None, None, 0))
    if not rows:
        lines.append((GRAY + ' 目前沒有 session' + RESET, None, None, 0))
    for r in rows:
        bg = SELECTED if r['current'] else ''

        def add(branch, left, color='', right='', right_color=GRAY, dot='', fold=None):
            """一列：樹枝 + 左側文字 + 靠右文字；整列都能點"""
            key = fold and r['sid'] + '/' + fold
            mark = '' if not fold else '▸ ' if key in folds else '▾ '
            used = 1 + sum(map(width, branch)) + len(mark) + (2 if dot else 0)
            room = inner - used - (sum(map(width, right)) + 1 if right else 0)
            left = fit(left, max(4, room))
            pad = ' ' * (room - sum(map(width, left)) + (1 if right else 0))
            lines.append((bg + ' ' + (GRAY + mark if dot else '') + (dot + '●' + RESET + bg + ' ' if dot else '')
                          + GRAY + branch + ('' if dot else mark) + RESET + bg + color + left + RESET + bg + pad
                          + right_color + right + RESET, r['window'], key, 5 if dot else cols))

        dot, color, text = STATUS.get(r['status'], (GRAY, GRAY, r['status']))
        tab = '分頁%d' % r['tab'] if r['tab'] else '別的視窗' if connected else ''
        cwd = r['cwd']
        if cwd == HOME or cwd.startswith(HOME + '/'):
            cwd = '~' + cwd[len(HOME):]
        # session 這列只有左邊的 ▾ ● 能開合，名稱留給跳轉
        add('', r['name'], BOLD, tab, dot=dot, fold='session')
        if r['sid'] + '/session' in folds:
            add('   ', text, color, ago(r['since']) if r['since'] else '')
            lines.append(('', None, None, 0))
            continue
        add('│  ', text, color, ago(r['since']) if r['since'] else '')
        if r['detail']:
            add('│  ', r['detail'], GRAY)
        add('│  ', cwd, GRAY)
        if r['skills']:
            last = not r['tree']
            shut = r['sid'] + '/skills' in folds
            add('└─ ' if last else '├─ ', 'skills' + (' ×%d' % len(r['skills']) if shut else ''),
                PURPLE, fold='skills')
            names = r['skills'][:MAX_SKILLS]
            if len(r['skills']) > MAX_SKILLS:
                names.append('還有 %d 個' % (len(r['skills']) - MAX_SKILLS))
            for i, name in enumerate([] if shut else names):
                add(('   ' if last else '│  ') + ('└─ ' if i == len(names) - 1 else '├─ '), name)
        # 收起來的節點：跳過樹枝比它長的列，也就是它的子孫
        tree, hide = [], None
        for i, row in enumerate(r['tree']):
            depth = len(row[0])
            if hide is not None and depth > hide:
                continue
            hide, below = None, 0
            for x in r['tree'][i + 1:]:
                if len(x[0]) <= depth:
                    break
                below += x[1] is not None
            fold = ('mcp' if row[1] is None else str(row[1])) if below else None
            shut = bool(fold) and r['sid'] + '/' + fold in folds
            if shut:
                hide = depth
            tree.append((row, fold, ' ×%d' % below if shut else ''))
        for i, ((branch, pid, name, ports, cpu, rss), fold, count) in enumerate(tree[:MAX_PROCS]):
            branch = ('└─ ' if i == 0 else '   ') + branch
            if pid is None:
                add(branch, name + count, GRAY, fold=fold)
                continue
            if ports:
                name = ' '.join(':%d' % p for p in ports[:2]) + ' ' + name
            add(branch, '%d %s%s' % (pid, name, count), ORANGE if ports else '',
                '%5.1f%% %5s' % (cpu, size(rss)), ORANGE if cpu >= 50 else GRAY, fold=fold)
        if len(tree) > MAX_PROCS:
            add('      ', '還有 %d 個程序' % (len(tree) - MAX_PROCS), GRAY)
        lines.append(('', None, None, 0))
    return lines


MOUSE = re.compile(rb'\x1b\[<(\d+);(\d+);(\d+)([Mm])')


def main():
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    transcripts, unseen, folds = Transcripts(), Unseen(), Folds()
    resized = [False]
    signal.signal(signal.SIGWINCH, lambda *_: resized.__setitem__(0, True))
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, lambda *_: sys.exit(0))
    out = sys.stdout
    out.write('\x1b[?1049h\x1b[?25l\x1b[?7l\x1b[?1000h\x1b[?1006h')
    offset, rows, connected, next_at, buf, shown = 0, [], True, 0.0, b'', None
    try:
        tty.setcbreak(fd)
        while True:
            size = os.get_terminal_size(fd)
            if time.monotonic() >= next_at or resized[0]:
                resized[0] = False
                rows, connected = collect(transcripts, unseen)
                next_at = time.monotonic() + REFRESH
            lines = build(rows, connected, size.columns, folds)
            offset = max(0, min(offset, len(lines) - size.lines))
            view = lines[offset:offset + size.lines]
            frame = '\x1b[H' + '\r\n'.join(t + '\x1b[K' for t, *_ in view) + '\x1b[J'
            if frame != shown:
                out.write('\x1b[?2026h' + frame + '\x1b[?2026l')
                out.flush()
                shown = frame
            if not select.select([fd], [], [], max(0, next_at - time.monotonic()))[0]:
                continue
            data = os.read(fd, 4096)
            if not data:
                return
            buf += data
            if b'q' in MOUSE.sub(b'', buf):
                return
            end = 0
            for m in MOUSE.finditer(buf):
                end = m.end()
                button, col, row, kind = int(m[1]), int(m[2]), int(m[3]) - 1, m[4]
                if button in (64, 65):
                    offset = max(0, offset + (3 if button == 65 else -3))
                elif button == 0 and kind == b'M' and row < len(view):
                    _, win, key, reach = view[row]
                    if key and col <= reach:
                        folds.toggle(key, {r['sid'] for r in rows})
                        end = len(buf)  # 版面變了，剩下的點擊位置已經不準
                        break
                    if win:
                        kitten('focus-window', '--match', 'id:%d' % win)
                        next_at = 0.0
            buf = buf[end:][-32:]
    except KeyboardInterrupt:
        pass
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)
        out.write('\x1b[?1000l\x1b[?1006l\x1b[?7h\x1b[?25h\x1b[?1049l')
        out.flush()


if __name__ == '__main__':
    toggle() if '--toggle' in sys.argv else main()

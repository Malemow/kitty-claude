#!/usr/bin/env python3
"""Claude 要連 ssh 時，自動在旁邊開窗格跑 kitten ssh，並直接在裡面操作。

  claude_ssh.py root@host '指令'     沒有窗格就先開；輸入指令、等它跑完、印出輸出
  claude_ssh.py root@host --read     只讀窗格目前的畫面
  選項：--timeout 秒數（預設 100）

需要 kitty.conf 的 allow_remote_control 和 listen_on。
這個檔案同時是 kitty 的 watcher，用來準確知道指令何時開始、結束。
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import time

VAR = 'claude_ssh'


def on_cmd_startstop(boss, window, data):  # 由 kitty 呼叫
    window.set_user_var('claude_start' if data['is_start'] else 'claude_end', str(time.time()))


def kitten(*args, text=None):
    exe = shutil.which('kitten') or '/Applications/kitty.app/Contents/MacOS/kitten'
    r = subprocess.run([exe, '@', '--to', os.environ['KITTY_LISTEN_ON'], *args],
                       input=(text or '').encode(), stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE, timeout=15)
    if r.returncode:
        sys.exit('kitty：' + r.stderr.decode('utf-8', 'replace').strip())
    return r.stdout.decode('utf-8', 'replace')


def find(dest):
    """只找 Claude 自己所在分頁裡的側邊窗格，不會用到別的視窗或分頁。"""
    me = int(os.environ['KITTY_WINDOW_ID'])
    for o in json.loads(kitten('ls')):
        for t in o['tabs']:
            if all(w['id'] != me for w in t['windows']):
                continue
            for w in t['windows']:
                if w.get('user_vars', {}).get(VAR) == dest:
                    return w
    return None


def screen(w):
    return kitten('get-text', '--match', 'id:%d' % w['id']).rstrip()


def wait(dest, ready, deadline, why):
    while True:
        w = find(dest)
        if w is None:
            sys.exit('窗格已關閉，連線失敗或中斷')
        if ready(w):
            return w
        if time.time() > deadline:
            print(screen(w))
            sys.exit('\n[逾時] ' + why)
        time.sleep(0.15)


def open_pane(dest):
    me = os.environ['KITTY_WINDOW_ID']
    kitten('launch', '--match', 'window_id:' + me, '--next-to', 'id:' + me,
           '--location=vsplit', '--bias=50', '--keep-focus', '--var', VAR + '=' + dest,
           '--watcher', os.path.abspath(__file__), '--title', 'Claude SSH ' + dest,
           *connect(dest))


def connect(dest):
    return [shutil.which('kitten') or '/Applications/kitty.app/Contents/MacOS/kitten', 'ssh', dest]


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('dest')
    p.add_argument('command', nargs='?')
    p.add_argument('--read', action='store_true')
    p.add_argument('--timeout', type=float, default=100)
    a = p.parse_args()
    if not os.environ.get('KITTY_LISTEN_ON') or not os.environ.get('KITTY_WINDOW_ID'):
        sys.exit('無法控制 kitty：請完全結束 kitty 再重開，讓 listen_on 生效')
    if a.read:
        w = find(a.dest)
        print(screen(w) if w else '沒有 %s 的窗格' % a.dest)
        return 0
    if not a.command or not a.command.isprintable():
        sys.exit('指令必須是單行、不含控制字元；多步驟請用 ; 或 && 連接')

    deadline = time.time() + a.timeout
    w = find(a.dest)
    if w is None:
        open_pane(a.dest)
        w = wait(a.dest, lambda w: w.get('at_prompt'), deadline,
                 '還沒看到遠端提示字元：可能在等使用者認證，或遠端 shell 不支援 kitty shell integration')
    elif not w.get('at_prompt'):
        print(screen(w))
        sys.exit('\n窗格正在執行別的程式，沒有送出指令')

    match, before = 'id:%d' % w['id'], w['user_vars'].get('claude_start')
    kitten('send-text', '--match', match, '--stdin', text='\x05\x15' + a.command + '\r')

    def finished(w):
        v = w['user_vars']
        return v.get('claude_start') != before and \
            float(v.get('claude_end') or 0) >= float(v['claude_start'])

    w = wait(a.dest, finished, deadline, '指令還在窗格裡執行，沒有中止；之後可用 --read 查看')
    sys.stdout.write(kitten('get-text', '--match', match, '--extent=last_cmd_output'))
    code = w.get('last_cmd_exit_status') or 0
    print('\n[exit %d]' % code)
    return code


if __name__ == '__main__':
    sys.exit(main())

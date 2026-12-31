# kitty-claude

在 [kitty](https://sw.kovidgoyal.net/kitty/) 裡使用 [Claude Code](https://claude.com/claude-code) 的兩個小工具，各自獨立，可以只裝其中一個。

| 檔案 | 功能 |
|---|---|
| `claude_sidebar.py` | 右側側邊欄：列出所有 Claude Code session 的狀態、skills、程序和 port，點一下跳到該視窗 |
| `skills/kitty-ssh` | Claude 要連遠端主機時，自動在右側分割窗格跑 `kitten ssh` 並在裡面操作，過程看得到 |

## 需求

- macOS（使用 `/usr/bin/python3`、`/usr/sbin/lsof` 和 macOS 的 `ps`）
- kitty：在 0.51.1 上開發，較舊的版本沒有測試過
- Claude Code
- 只用 Python 標準函式庫，不用裝套件

## 安裝

SSH 窗格（skill，需要 Node.js）：

```bash
npx skills add Malemow/kitty-claude -s kitty-ssh -g -a claude-code
```

側邊欄：

```bash
mkdir -p ~/.config/kitty
curl -fsSL https://raw.githubusercontent.com/Malemow/kitty-claude/main/claude_sidebar.py -o ~/.config/kitty/claude_sidebar.py
```

在 `~/.config/kitty/kitty.conf` 加上：

```conf
# 右側分割需要 splits layout
enabled_layouts splits,stack

# cmd+b 開關側邊欄
map cmd+b launch --type=background --allow-remote-control /bin/sh -c 'exec /usr/bin/python3 "$HOME/.config/kitty/claude_sidebar.py" --toggle'

# SSH 窗格用；只裝側邊欄的話不需要這兩行
allow_remote_control socket-only
listen_on unix:${TMPDIR}/kitty-claude
```

如果已經設定過 `enabled_layouts`，確認裡面有 `splits` 即可。最後**完全結束 kitty 再重開**，`listen_on` 才會生效。

> [!WARNING]
> `allow_remote_control` 和 `listen_on` 會讓能存取該 socket 的本機程式控制 kitty，包括讀取畫面和送出按鍵。這裡只開放 socket，並放在只有自己能進入的 `TMPDIR`。

## 側邊欄

- `cmd+b`：開啟或關閉
- 點 session：跳到該視窗
- 點 `▾`／`▸`：收合或展開
- 滾輪：捲動；`q`：關閉

只讀取 `~/.claude` 裡的 session 檔和對話紀錄，不會修改，也不會連網。收合狀態存在 `~/.cache/claude-sidebar-folds.json`。

session 檔是 Claude Code 的內部格式，日後改版可能會讓側邊欄失效。

## SSH 窗格

裝好 skill 後直接跟 Claude 說「到 user@host 看一下 nginx 狀態」即可。也可以在 kitty 裡手動執行：

```bash
/usr/bin/python3 ~/.claude/skills/kitty-ssh/scripts/claude_ssh.py user@host 'uptime'
/usr/bin/python3 ~/.claude/skills/kitty-ssh/scripts/claude_ssh.py user@host --read
```

- 同一個分頁裡，同一台主機會重複使用同一個窗格。
- 密碼、host key 確認和 sudo 由你自己在窗格裡輸入。
- 遠端 shell 要是 bash、zsh 或 fish（需要 kitty shell integration）。
- Claude 會用你的權限在遠端執行指令，請留意 Claude Code 的權限設定。

## 授權

[MIT](LICENSE)

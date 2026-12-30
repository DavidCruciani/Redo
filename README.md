# Redo

Redo is a local workspace for organizing project tasks and running them with Codex, Claude Code, or Ollama. Each project has a **To-do list** and a **Chats** tab. Tasks show their creation date, current status, and linked chat.

## Set up Redo

Create a Python virtual environment and install the dependencies. Keep your existing `config.py` if you already use Redo.

```bash
python3 -m venv env
source env/bin/activate
pip install -r requirements.txt
cp -n config.py.default config.py
```

## Linux desktop app

On Ubuntu or Debian, use the system Python (`/usr/bin/python3`) for the virtual environment. Install the desktop libraries and add Redo to your applications menu from the project directory.

```bash
sudo apt install python3-gi gir1.2-gtk-3.0 gir1.2-webkit2-4.1
env/bin/python desktop.py --install
```

Open **Redo** from the applications menu or run `env/bin/python desktop.py`. The launcher uses this checkout and virtual environment. Run the install command again if you move them.

Redo starts a local server on the configured port and uses your existing workspace. If you already started the browser server on that port, keep it running while using the desktop window. Closing the window leaves that server alone. When the desktop app starts its own server, closing the window lets running turns finish before the server stops. Reopening Redo during a turn brings back the same window.

Use **Browse** to choose a project folder. Press **Ctrl+J** for a new chat, **Ctrl+K** to search, **Alt+Left/Right** to navigate, and **Ctrl+Plus/Minus** to zoom. **Ctrl+0** resets zoom.

## Run in a browser

```bash
python app.py
```

Open [Redo on localhost](http://127.0.0.1:7009). If that port is in use, start with `REDO_PORT=7048 python app.py` and open [port 7048](http://127.0.0.1:7048). Redo creates an empty local workspace on first launch.

Development mode enables Flask debug mode and the interactive debugger on localhost. Restart the server to pick up Python changes after any active Codex turns finish.

## Choose a provider

Open **LLM settings** and choose a provider, model, and effort level for new chats and task runs. Effort choices come from the selected model when available. Choose **Provider default** to use the provider’s settings. Each chat keeps its provider, model, and effort for follow-ups.

- **Codex** uses the [Codex CLI](https://learn.chatgpt.com/docs/non-interactive-mode). Sign in with `codex login`. Redo uses `codex` on your PATH or the executable specified by `REDO_CODEX_BIN`.
- **Claude Code** uses the [Claude Code CLI](https://code.claude.com/docs/en/headless). Sign in with `claude auth login`. Redo uses `claude` on your PATH or the executable specified by `REDO_CLAUDE_BIN`.
- **Ollama** uses the [Ollama chat API](https://docs.ollama.com/api/chat) for text conversations. Its installed models appear when you select Ollama. The default server URL is `http://127.0.0.1:11434`.

## Suggested follow-ups

After a reply, select **Suggested follow-up** above the message box to put the question in your draft. Edit it and send it when ready, or dismiss it with **×**. Suggestions stay hidden while you type.

This is on by default. When you view a completed chat with an empty draft, Redo uses a separate request to the chat’s provider and model. It includes up to 2,000 characters of your latest message and the last 4,000 characters of the answer. The request can count toward model usage. Redo saves the suggestion locally and reuses it when you reopen the chat. Turn it off in **LLM settings** by clearing **Suggest a follow-up question**.

Codex suggestions require support for isolated, tool-free threads (tested with CLI 0.180.0). Ollama suggestions require the same server URL used for the reply, so older replies without a recorded URL are skipped. If generation fails, you can still type and send your own message.

## Link a local ChatGPT desktop project

1. Use the same signed-in Codex CLI and Codex home as the desktop app. Redo uses the [Codex app server](https://learn.chatgpt.com/docs/app-server) project and thread APIs, tested with CLI 0.180.0.
2. In **New project** or **Project settings**, choose a **ChatGPT desktop project**. Redo fills in blank name and folder fields. Check the folder where new turns will run and save.
3. Open **Chats** to search the linked project's active local chats. Opening a desktop chat saves its text in Redo and lets you continue the same thread or link it to a task. Imported chats keep their original working folder. Attachments, tool logs and desktop file diffs stay in the desktop app.
4. Choose **Codex** in **LLM settings** to start new shared chats or task runs. Use **Open in ChatGPT** to [open that thread on desktop](https://learn.chatgpt.com/docs/app/commands).

While the Redo tab is visible, it checks the selected project and open conversation every five seconds. It also checks when you return to the tab. New messages preserve your draft and keep your place if you’re reading older replies. The refresh buttons are optional.

Redo connects to the running Codex app server through its local Unix socket so connected clients can receive new chat and turn notifications. If the socket is unavailable, Redo uses a separate CLI process with the same saved history. In that case the desktop app decides when to reload the conversation. Finish a turn in one app before sending from the other.

The link covers local Codex projects. Cloud-only ChatGPT conversations, Claude Code and Ollama are outside this integration. Redo checks project IDs, including older assignments read from the desktop settings database, so projects can share a folder. Choosing **No link** stops discovery and project assignment for new chats. Saved conversations keep their original session IDs and can still be resumed.

## Add multiple tasks

Choose **Add task** and paste several lines into **Title**, or select **Add multiple tasks** to type a list. Enter one task per line, then select **Add tasks**.

Redo keeps the original order, removes bullets and unchecked boxes (`- [ ]`), and skips blank lines and checked items (`- [x]` or `- [X]`). If a title exceeds 160 characters, Redo points out the line so you can fix it before any tasks are saved.

## Run a task

1. For Codex or Claude Code, create a project and use **Browse** next to **Local folder** to choose where the CLI should work.
2. Add a task and choose **Run with** the selected provider. The task title and description start a new chat. Open its linked chat to send follow-ups.
3. Redo moves a new task to **Ongoing** during the turn and to **Under review** when it succeeds. Set the task to **Closed** after review to move it to the project’s **Closed tasks** tab.

On Linux, Redo sends a desktop notification when a task run or a follow-up in its linked chat succeeds or fails. Start Redo in a desktop session with `notify-send` installed. You can close the browser tab while the turn runs.

The Redo browser tab and the **Task responses** link show how many chats have unread task results across your projects. View the finished turn in its chat to clear its count.

When Codex or Claude Code edits files, **Changed files** appears after that turn. Select a file to see its diff. Diffs saved before Redo recorded their message links are available under **Earlier file changes** near the chat heading. Redo captures the before and after state of the project folder for each turn. Git projects include tracked files and new files Git does not ignore.

Run Redo as a single local process. Redo stores project tasks and chat history in SQLite. Codex uses its workspace-write sandbox, and Claude Code uses its `acceptEdits` permissions.

## Contributing

See the [contribution guide](CONTRIBUTING.md) for the AI credit trailer.

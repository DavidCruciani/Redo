# Redo

Redo is a local workspace for organizing project tasks and running them with Codex, Claude Code, or Ollama. Each project has a **To-do list** and a **Chats** tab. Tasks show their creation date, current status, and linked chat.

## Run locally

Create a Python virtual environment, install the dependencies, and start Redo.

```bash
python3 -m venv env
source env/bin/activate
pip install -r requirements.txt
cp config.py.default config.py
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

## Run a task

1. For Codex or Claude Code, create a project and use **Browse** next to **Local folder** to choose where the CLI should work.
2. Add a task and choose **Run with** the selected provider. The task title and description start a new chat. Open its linked chat to send follow-ups.
3. Redo moves a new task to **Ongoing** during the turn and to **Under review** when it succeeds. Set the task to **Closed** after review to move it to the project’s **Closed tasks** tab.

On Linux, Redo sends a desktop notification when a task run or a follow-up in its linked chat succeeds or fails. Start Redo in a desktop session with `notify-send` installed. You can close the browser tab while the turn runs.

The Redo browser tab and the **Task responses** link show how many chats have unread task results across your projects. View the finished turn in its chat to clear its count.

After Codex or Claude Code changes files, open **Changed files** at the bottom of the chat and select a file to see its diff. Redo captures the before and after state of the project folder for each turn and saves the diffs with the chat. Git projects include tracked files and new files Git does not ignore.

Run Redo as a single local process. Redo stores project tasks and chat history in SQLite. Codex uses its workspace-write sandbox, and Claude Code uses its `acceptEdits` permissions.

## Contributing

See the [contribution guide](CONTRIBUTING.md) for the AI credit trailer.

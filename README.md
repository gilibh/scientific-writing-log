# Scientific Writing Log

A Claude Code plugin that records how students write a paper, for a research study, with their consent.

Works on Windows and Mac.

## Installation

**You need:**

- A paid Claude plan
- [VS Code](https://code.visualstudio.com) with the **Claude Code** extension
- The `scientific-writing-log.json` file from the researcher
- Git and Python:

| | Windows | Mac |
|---|---|---|
| Install | [Git](https://git-scm.com/download/win) and [Python](https://www.python.org/downloads/) (check `Add python.exe to PATH`) | Open **Terminal** and run `xcode-select --install` (installs both) |
| Check | `python --version` | `python3 --version` |

**Steps:**

1. In the Claude message box, type `/plugins`.
2. **Marketplaces** tab: add `gilibh/scientific-writing-log`.
3. **Plugins** tab: install `scientific-writing-log` and choose **Install for you**.
4. In VS Code, open your paper folder (**File → Open Folder**).
5. Put `scientific-writing-log.json` in that folder, next to `main.tex`.
6. Open a new Claude chat and type `Hi`.
7. Read the explanation. To agree, send `I agree`.

## What is collected

- Your messages to Claude and Claude's replies
- Your answers to Claude's question boxes
- The content and changes of `.tex`, `.bib` and `.md` files in your paper folder
- Your participant code, the time and a session ID

## What is not collected

- Anything before you agree
- PDFs and other file types
- The `sources/` folder and `README.md` files
- Files outside your paper folder
- Anything, if the study file is on the Desktop, in Documents or in Downloads

Everything you type in the chat is collected, including personal details.

## Where it goes

To the researcher's server. You can read your copy in `study-log.md` in your paper folder.

## Stop or decline

- Decline: `I do not agree`
- Stop at any time: `stop logging`
- Start again: `I agree`

## Problems

| Problem | Solution |
|---|---|
| No explanation after `Hi` | Check the file name and folder, run **Developer: Reload Window** (`Ctrl+Shift+P`, on Mac `Cmd+Shift+P`), and open a new chat. |
| Claude asks you to move the file | Move it into your paper folder and open a new chat. |
| Mac: nothing reaches the researcher, and Python was installed from python.org | In **Applications → Python**, double-click **Install Certificates.command**. |
| No internet | Keep working. The data is sent later. |

Do not share `scientific-writing-log.json`. It is personal.

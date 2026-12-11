# Team skills

A skill is a playbook your agent follows: a `SKILL.md` that says what to do, step by step, and the text files beside it (examples, templates, scripts). RouterGrowth keeps your skills in your workspace, so you write one once and every agent you connect can use it: Claude Code, Cursor, Codex, claude.ai, ChatGPT, the RouterGrowth app and your loops. Share a skill with your team and your teammates' agents use it too. Skills are free.

## Upload a skill

In the [RouterGrowth app](https://app.routergrowth.com/connect/skills), open **Skills** and click **Upload a skill**. You can drop in:

- a skill folder, with its `SKILL.md` and the files beside it;
- a `.zip` or `.skill` file holding one;
- a single `SKILL.md` or any markdown file.

Pick **Only me** or **The team**, then **Upload**. Uploading a skill with the same name again replaces it with the new version.

Your agent can do the same from a conversation. Ask it to "share my cold-email skill with my team on RouterGrowth": it reads the folder and saves it with the `skill_write` tool.

### What a skill holds

The [Agent Skills](https://agentskills.io) format Claude Code and the other agents read:

```markdown
---
name: cold-email-voice
description: Write a first cold email in our house voice. Use for any first email to a new lead.
---

# Cold email voice

Four lines, no greeting fluff. See references/examples.md for three good ones.
```

- **name**: lowercase letters, digits and hyphens, unique in the workspace. A file without one takes its folder's or its file's name.
- **description**: what the skill does and when to use it. Agents pick a skill by this line, so say when it applies. A file without one takes its first paragraph.
- **Files**: up to 50 text files beside `SKILL.md` (markdown, templates, scripts, CSV, JSON), 500,000 characters in all. Images and other binary files are left out.

## Only me or the team

| | Who sees and uses it | Who changes it |
| --- | --- | --- |
| **Only me** | You, and the agents you connected. | You. |
| **The team** | Everyone in the workspace, and every agent they connected. | You, and the workspace's admins. |

Share or take back a skill at any time from its card. An admin may take back, change or delete any team skill; a skill kept for one person stays theirs alone. To keep your own version of a teammate's skill, download it and upload it under another name.

## How agents use them

Every agent connected to RouterGrowth over [MCP](/docs/quickstart-mcp) gets two tools:

| Tool | What it does |
| --- | --- |
| `skills` | No arguments: the skills you may use, each with its description. `name`: one skill in full (its `SKILL.md` and the list of its files). `name` with `file`: one of its files. `with_files`: every file's text at once. |
| `skill_write` | `save` a skill (`content` is the text of `SKILL.md`, `files` the files beside it, `scope` `personal` or `team`), `share` one (set its `scope`), or `delete` one (with `confirm: true`). |

When an agent connects, the server tells it the name and description of every skill it may use, so it knows when one fits the task and reads it in full before it starts. Ask by name to be sure: "use the cold-email-voice skill on these ten leads".

Loops and the app's agents read your skills the same way: a loop runs with its author's access, so it uses the team's skills and its author's own.

Skills come from people in your workspace, not from RouterGrowth: share only what you would hand to a colleague, and read a skill before you let an agent act on it unattended.

## Use a skill offline

**Download** on a skill's card gives you its folder as a `.zip`. Unzip it into your agent's skills folder, for Claude Code `~/.claude/skills/` (yours) or `.claude/skills/` (one project). An agent can also install one for you: "install the team skill cold-email-voice in my skills folder" reads it with `with_files` and writes the files.

A downloaded copy does not follow later changes; the connected tools always read the current version.

## REST routes

Any key or session of the workspace. A request acts for the person behind its credential, as in [Team access](/docs/team).

| Route | What it does |
| --- | --- |
| `GET /v1/skills` | The skills you may use. `?scope=team` or `personal` for one kind. |
| `GET /v1/skills/{name}` | One skill: its `SKILL.md` in `content` and its files. `?file=references/examples.md` for one file, `?with_files=true` for every file's text. |
| `POST /v1/skills` | `{"content", "files", "scope", "name"}`: save a new skill, or a new version of one you may change. `scope` defaults to `personal` for a new skill. |
| `PATCH /v1/skills/{name}` | `{"scope"}`: `team` shares it, `personal` takes it back. |
| `DELETE /v1/skills/{name}` | Delete it. Agents stop seeing it at once. |

A skill you may not change answers `forbidden` with who shared it; a name someone else already keeps for themselves answers `conflict`.

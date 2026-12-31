# Web chat and Agent Skills

The web chat can add administrator-installed Agent Skills to an LLM request.
Skills are available when they are stored under:

```text
<SKILLS_DIR>/skills/<skill-id>/SKILL.md
```

Each `SKILL.md` must begin with YAML front matter containing non-empty
`name` and `description` fields. The default `SKILLS_DIR` is
`/usr/share/agent-skills`; set the environment variable to use another
directory. A missing or unreadable directory, or an invalid skill file, does
not prevent the chat from working.

Users open the **Skills** menu and choose up to five skills. Typing in the
menu's search box narrows the list by name and description (case and
diacritics are ignored); arrows move through the matches, Enter ticks one and
Esc clears the search, then closes the menu. The chat adds only
those skill instructions to the system context for each request and includes
them in the context-size estimate. The selection is kept in that user's
browser preferences. The server validates every selected ID against the
installed catalog; browsers cannot submit arbitrary file paths or skill
contents.

Skills are read-only guidance for the model. MCPrack does not execute skill
files or give the model filesystem access. MCP tool permissions and approvals
continue to be enforced independently of any selected skill.

## Page layout

The page fills the window: the conversation scrolls, the message box stays at
the bottom. The box holds attached files, the text field (it grows with the
text), and a toolbar with attachment, server group, skills, model and reasoning
settings, the send button and the MCP server strip. Tool, context, spend and
storage figures are shown under it. **Keep**, **New chat** and **More**
(auto-run, approvals, compacting, downloads) are at the top; on wide screens
**New chat** is in the chat list only. Every assistant reply has a **Copy**
button, and the next message can be typed while a reply is still arriving.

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

Users open the **Skills** menu and choose up to five skills. The chat adds only
those skill instructions to the system context for each request and includes
them in the context-size estimate. The selection is kept in that user's
browser preferences. The server validates every selected ID against the
installed catalog; browsers cannot submit arbitrary file paths or skill
contents.

Skills are read-only guidance for the model. MCPrack does not execute skill
files or give the model filesystem access. MCP tool permissions and approvals
continue to be enforced independently of any selected skill.

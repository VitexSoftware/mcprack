# Training mode ("pay with data")

Training mode lets an administrator offer selected users a way to use local
language models without being billed for the tokens: instead of paying money,
the user agrees that their prompts and the model's answers are kept and used for
training language models.

The feature is off until it is switched on in configuration and granted to a
user.

## How it works

- An administrator grants the option to a user ("May pay with data" on the user
  form, or `mcprack training grant <user>` / the admin API).
- The user reads the terms and gives consent on `/account/training` (or via the
  API / the management MCP tools). Consent is their own action and is recorded
  with the current terms version.
- While the mode is active, calls to **local** models (`provider == "local"`)
  made through the LLM gateway (`/llm/v1`) and through the web chat are not
  billed (`cost_usd = 0`). The list price is still recorded as `list_cost_usd`
  for reporting.
- The request and the answer are stored as a `TrainingSample` (source
  `gateway` or `web-chat`). Only the conversation content is kept (messages,
  tool calls / tool results and generation parameters); authentication headers
  and provider credentials are never stored. Very large payloads are truncated
  or skipped (`TRAINING_SAMPLE_MAX_BYTES`).

What is **not** collected and is billed as usual:

- calls to external providers such as OpenRouter (nothing sent there is kept);
- embeddings (no answer to learn from);
- users who were not granted the option, or who did not consent, or whose
  consent no longer matches the current terms version.

## Consent and data control

- Withdrawing consent stops collection immediately. The user can withdraw with
  or without deleting the data already collected.
- The user can delete their collected data at any time (`Delete my collected
  data` on `/account/training`, or `DELETE /api/v1/me/training?delete_data=1`).
- An administrator can delete a user's collected data from the user form or via
  `DELETE /api/v1/admin/users/<id>/training-samples`.
- Raising `TRAINING_CONSENT_VERSION` invalidates existing consents; users must
  agree to the new terms before collection resumes.

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `TRAINING_MODE_ENABLED` | `false` | Turns the whole feature on. |
| `TRAINING_CONSENT_VERSION` | `1` | Version of the terms. Changing it voids existing consents. |
| `TRAINING_SAMPLE_MAX_BYTES` | `2097152` (2 MiB) | Maximum stored size of one sample (request + response). Larger content is truncated or skipped. |
| `TRAINING_SAMPLE_RETENTION_DAYS` | `0` | Delete samples older than this many days during `mcprack chat-cleanup`. `0` keeps them. |

## CLI

```bash
mcprack training grant <username>
mcprack training revoke <username>
mcprack training export [--since YYYY-MM-DD] [--output FILE]
```

The export is JSON Lines (one sample per line) and is pseudonymous (no user name
or id). The export is audited.

## API and MCP

- `GET /api/v1/me/training` - status for the signed-in user (`profile:read`).
- `PUT /api/v1/me/training` - record consent (`{"consent": true, "version": "<current>"}`), browser session only.
- `DELETE /api/v1/me/training?delete_data=1` - withdraw consent and optionally delete data (`selections:manage`).
- `GET /api/v1/admin/training/export?since=YYYY-MM-DD` - export samples as JSONL (admin, fresh session).
- `DELETE /api/v1/admin/users/<id>/training-samples` - delete a user's samples (admin).

Management MCP tools: `mcprack_get_training_status`,
`mcprack_withdraw_training_consent` (the tools dispatch to the same API).

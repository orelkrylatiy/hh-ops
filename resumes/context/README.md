# Resume-scoped candidate context

The AI receives the context matching the active resume alias. Shared defaults
live in `default/`; account-specific files override them:

```text
resumes/context/default/primary.md
resumes/context/default/ai-engineer.md
resumes/context/account2/primary.md
```

The account directory name must match the HH profile name from `.profiles`.
Keep the alias in sync with `resume_aliases` in that profile's `config.json`.

This directory is local-only: Git tracks this README, but ignores candidate
context files. Keep the Markdown files in this path in your working copy and
do not force-add them.

Do not put instructions for the model here. This is factual candidate data and
communication rules only.

For auditing and backing up private resume data outside this public repository,
see [docs/PRIVATE_DATA.md](../../docs/PRIVATE_DATA.md).

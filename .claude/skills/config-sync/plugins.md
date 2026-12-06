# Recommended Claude Code plugins

Hand-curated, **not** a generated inventory: it records which plugins are worth
proposing on a fresh machine, nothing about versions or caches. Plugins are
per profile (`~/.claude` plus each `~/.claude-<org>`), so propose and install
once per `CLAUDE_CONFIG_DIR`. Always `claude plugin install`; never add a plugin
to `enabledPlugins` without installing it (that produces a recurring "enabled
but not installed" panel error).

Install pattern: `claude plugin install <name>@<marketplace>`. Ask before each
tier; don't install silently.

Authoring and Situational plugins eat always-loaded context (agents, skills,
deferred tool names). After installing one, set it to `false` in the user
`enabledPlugins` and enable it per project in that project's
`.claude/settings.json`.

| Plugin | Tier | Why / cost |
|---|---|---|
| `claude-mem@thedotmack` | Auto | Persistent memory. Installed at restore step 10, already in the settings template. |
| `ponytail@ponytail` | Auto | Lazy-senior-dev mode. Installed at restore step 10, already in the settings template. |
| `superpowers@anthropic-plugin-directory` | Core | Process skills (brainstorming, debugging, TDD, plans). |
| `feature-dev@anthropic-plugin-directory` | Dev workflow | Guided feature development with explorer/architect/reviewer agents. |
| `code-simplifier@anthropic-plugin-directory` | Dev workflow | Cleanup pass on recent changes. |
| `code-review-anthropics@anthropic-plugin-directory` | Dev workflow | PR review. |
| `claude-md-management@anthropic-plugin-directory` | Dev workflow | Audit and revise CLAUDE.md files. |
| `remember@claude-plugins-official` | Dev workflow | Session handoff notes. |
| `skill-creator@anthropic-plugin-directory` | Authoring | Build and evaluate skills. |
| `plugin-dev@anthropic-plugin-directory` | Authoring | Build plugins, hooks, MCP integrations. |
| `vercel@anthropic-plugin-directory` | Situational | Needed when deploying websites to Vercel. Heavy: ~151M plugin cache and ~300 deferred MCP tools, so keep it off globally (`"vercel@anthropic-plugin-directory": false` in the user settings) and switch it on per project with `enabledPlugins` in that project's `.claude/settings.json`. |
| `chrome-devtools-mcp@claude-plugins-official` | Situational | Browser debugging and performance traces. |
| `frontend-design@claude-plugins-official` | Situational | UI design guidance when building frontends. |
| `travel-vibes-trip-itineraries@anthropic-plugin-directory` | Situational | Trip planning. |

## Marketplaces

- `anthropic-plugin-directory`: built into Claude Code, no `marketplace add`
  needed (`claude plugin marketplace list` shows it as "Built in"). Not yet
  verified on a brand-new org profile; check with
  `CLAUDE_CONFIG_DIR=~/.claude-<org> claude plugin marketplace list`.
- `claude-plugins-official`: GitHub `anthropics/claude-plugins-official`. Org
  profiles may lack it. If missing, run
  `claude plugin marketplace add anthropics/claude-plugins-official` before
  installing `remember`, `chrome-devtools-mcp` or `frontend-design`.
- `thedotmack` and `ponytail`: added by restore step 10 (and by
  `--new-profile` for org profiles).

Plugin IDs drift between marketplaces over time (vercel moved from
`claude-plugins-official` to `anthropic-plugin-directory`). If an install says
the plugin isn't found, run `claude plugin marketplace list` and search the
other marketplace before concluding it's gone.

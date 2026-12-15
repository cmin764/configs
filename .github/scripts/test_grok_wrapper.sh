#!/usr/bin/env bash
# Exercises the .zshrc `grok` wrapper against a fake `grok` binary on PATH
# (it dumps its env and args), with HOME pointing at a throwaway directory,
# so no xAI usage and no live profile is touched.
set -uo pipefail

REPO_ROOT=$(cd "$(dirname "$0")/../.." && pwd)
TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT
command -v zsh >/dev/null || { echo "skip: zsh not installed"; exit 0; }

H="$TMP/home"; PROJ="$H/Work/Acme/app"
mkdir -p "$TMP/bin" "$H/.claude" "$H/.claude-acme/projects/-$(echo "${PROJ#/}" | tr -c 'a-zA-Z0-9\n' '-')/memory" "$PROJ"
cat > "$TMP/bin/grok" <<'SH'
#!/usr/bin/env bash
env | grep '^GROK_CLAUDE_' | sort
printf 'ARG:%s\n' "$@"
SH
chmod +x "$TMP/bin/grok"

printf '@~/.claude/CLAUDE.base.md\n@~/.claude-mem/RULES.md\n' > "$H/.claude/CLAUDE.md"
printf 'PERSONAL-BASE\n@~/.claude/RTK.md\n' > "$H/.claude/CLAUDE.base.md"
printf 'PERSONAL-RTK\n' > "$H/.claude/RTK.md"
printf '@~/.claude-acme/CLAUDE.base.md\n@~/.claude-mem-acme/MY-RULES.md\n' > "$H/.claude-acme/CLAUDE.md"
printf 'ACME-BASE\n' > "$H/.claude-acme/CLAUDE.base.md"
printf -- '- ACME-MEMORY-POINTER\n' > "$H/.claude-acme/projects/-$(echo "${PROJ#/}" | tr -c 'a-zA-Z0-9\n' '-')/memory/MEMORY.md"

# only the wrapper block of .zshrc, so the rest of the file never runs
sed -n '/^# >>> grok-wrapper/,/^# <<< grok-wrapper/p' "$REPO_ROOT/.zshrc" > "$TMP/wrapper.zsh"
run() { (cd "$1" || exit; shift; env -i HOME="$H" PWD="$PWD" PATH="$TMP/bin:/usr/bin:/bin" "$@" zsh -c "source $TMP/wrapper.zsh; grok ${GROK_ARGS:-}"); }

fails=0
ok()   { echo "ok   $1"; }
fail() { echo "FAIL $1"; fails=$((fails+1)); }
has()  { grep -qF -- "$2" <<<"$1"; }

p=$(run "$PROJ")
has "$p" PERSONAL-BASE && has "$p" PERSONAL-RTK && ok "personal: baseline and nested import inlined" || fail "personal context: $p"
has "$p" RULES.md && fail "claude-mem import not skipped" || ok "claude-mem import skipped"
has "$p" GROK_CLAUDE_AGENTS_ENABLED=0 && has "$p" GROK_CLAUDE_RULES_ENABLED=0 && ok "agents and rules import off" || fail "agents/rules not off"
has "$p" GROK_CLAUDE_SKILLS_ENABLED && fail "personal session must keep skills" || ok "personal: skills/hooks/MCPs left on"
has "$p" ACME && fail "personal session saw org content" || ok "personal: no org content"

o=$(run "$PROJ" CLAUDE_CONFIG_DIR="$H/.claude-acme")
has "$o" ACME-BASE && has "$o" ACME-MEMORY-POINTER && ok "org: org baseline and memory index" || fail "org context: $o"
has "$o" PERSONAL && fail "org session leaked personal content" || ok "org: no personal content"
has "$o" GROK_CLAUDE_SKILLS_ENABLED=0 && has "$o" GROK_CLAUDE_HOOKS_ENABLED=0 && has "$o" GROK_CLAUDE_MCPS_ENABLED=0 && ok "org: skills, hooks, MCPs off" || fail "org switches missing"

s=$(GROK_ARGS="inspect" run "$PROJ")
has "$s" "ARG:inspect" && ! has "$s" "ARG:--rules" && ! has "$s" GROK_CLAUDE_ && ok "subcommand (personal): no --rules, native import kept" || fail "subcommand: $s"
so=$(GROK_ARGS="inspect" run "$PROJ" CLAUDE_CONFIG_DIR="$H/.claude-acme")
has "$so" GROK_CLAUDE_AGENTS_ENABLED=0 && has "$so" GROK_CLAUDE_RULES_ENABLED=0 && ok "subcommand (org): personal import stays off" || fail "subcommand org: $so"

f=$(GROK_ARGS="--resume abc" run "$PROJ")
has "$f" "ARG:--rules" && has "$f" "ARG:--resume" && ok "flags pass through after --rules" || fail "flags: $f"

echo "$fails failure(s)"; [ "$fails" -eq 0 ]

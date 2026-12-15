# Aliases
alias brew-all="brew update && brew upgrade && brew cleanup && brew doctor"

# Line editing: Fn+Left/Right (Home/End) and Option+Left/Right (word jump).
# zsh's emacs keymap doesn't bind these out of the box -- iTerm2 sends the
# terminfo Home/End sequence for Fn+arrows (application-keypad \eOH/\eOF on
# this TERM, xterm-256color) and xterm's CSI modifier-arrow form for
# Option+arrows (\e[1;3D / \e[1;3C, modifier code 3 = Option), neither of
# which zsh's stock bindings recognize on their own.
bindkey "${terminfo[khome]:-\eOH}" beginning-of-line
bindkey "${terminfo[kend]:-\eOF}" end-of-line
bindkey "\e[H" beginning-of-line   # normal (non-application) cursor mode fallback
bindkey "\e[F" end-of-line
bindkey "\e[1;3D" backward-word    # Option+Left
bindkey "\e[1;3C" forward-word     # Option+Right

# Completions: full rebuild once a day, cached otherwise
[[ -d "$HOME/.docker/completions" ]] && fpath=("$HOME/.docker/completions" $fpath)
autoload -Uz compinit
if [[ -n ${ZDOTDIR:-$HOME}/.zcompdump(#qN.mh+24) ]]; then
    compinit
else
    compinit -C
fi
(( $+commands[register-python-argcomplete] )) && eval "$(register-python-argcomplete pipx)"
[ -s "$HOME/.bun/_bun" ] && source "$HOME/.bun/_bun"

# pyenv shell integration
(( $+commands[pyenv] )) && eval "$(pyenv init - zsh)"

# NVM
if (( $+commands[brew] )); then
    _nvm_prefix="$(brew --prefix nvm 2>/dev/null)"
    if [[ -n "$_nvm_prefix" && -s "$_nvm_prefix/nvm.sh" ]]; then
        source "$_nvm_prefix/nvm.sh"
        [[ -s "$_nvm_prefix/etc/bash_completion.d/nvm" ]] && source "$_nvm_prefix/etc/bash_completion.d/nvm"
    fi
    unset _nvm_prefix
fi

# Claude Code: disable auto-update; run `claude update` manually to upgrade
export DISABLE_AUTOUPDATER=1

# Claude Code: swap the whole config dir (and with it, the Keychain-backed
# login) per ~/Work/<org> dir. Falls back to the default ~/.claude login when
# no ~/.claude-<org> profile exists yet -- nothing to set up for personal
# repos or orgs that don't need a separate account.
# To add one: `python3 .claude/skills/config-sync/scripts/sync.py --new-profile <org>`
# from the configs repo -- browser login, shared skills/hooks, plugins, and a
# paired ~/.claude-mem-<org> dir on its own ports. Both dirs matter:
# claude-mem's worker is a machine-wide singleton keyed by port, so two
# profiles on the default port share one worker (its data dir and account),
# and claude-mem bills whichever login the exported CLAUDE_CONFIG_DIR names
# (14.x), so a worker spawned without it falls back to the DEFAULT login --
# see config-sync's SKILL.md step 7.
_claude_config_dir_by_pwd() {
    case "$PWD" in
        "$HOME"/Work/*)
            local rest="${PWD#$HOME/Work/}"
            local org="${rest%%/*}"
            local dir="$HOME/.claude-${(L)org}"
            local mem_dir="$HOME/.claude-mem-${(L)org}"
            if [ -d "$dir" ]; then
                export CLAUDE_CONFIG_DIR="$dir"
                [ -d "$mem_dir" ] && export CLAUDE_MEM_DATA_DIR="$mem_dir" || unset CLAUDE_MEM_DATA_DIR
            else
                unset CLAUDE_CONFIG_DIR CLAUDE_MEM_DATA_DIR
            fi
            ;;
        *)
            unset CLAUDE_CONFIG_DIR CLAUDE_MEM_DATA_DIR
            ;;
    esac
}
autoload -Uz add-zsh-hook
add-zsh-hook chpwd _claude_config_dir_by_pwd
_claude_config_dir_by_pwd

# >>> grok-wrapper
# Grok reads only ~/.claude (never CLAUDE_CONFIG_DIR) and ignores CLAUDE.md
# @imports, so on its own an org session would get the personal profile's
# context. This hands grok the ACTIVE profile's CLAUDE.md (imports inlined)
# and project memory index as appended system rules, so they survive
# compaction, and switches off grok's own ~/.claude import so nothing loads
# twice. In an org session (CLAUDE_CONFIG_DIR set) personal skills, hooks and
# MCP servers are switched off too. Only launches through this function are
# covered; an IDE or subcommand (`grok agent stdio`) falls back to the native ~/.claude import (personal) or loads none (org).
_grok_inline() {  # file depth: print file with @imports inlined, claude-mem ones skipped
    local f="$1" depth="$2" line target
    while IFS= read -r line || [ -n "$line" ]; do
        if [[ "$line" == @* && "$line" != *claude-mem* && "$depth" -lt 5 ]]; then
            target="${line#@}"; target="${target/#\~/$HOME}"
            [[ "$target" != /* ]] && target="${f:h}/$target"
            if [[ -f "$target" ]]; then _grok_inline "$target" $((depth + 1)); continue; fi
        fi
        [[ "$line" == @*claude-mem* ]] && continue
        print -r -- "$line"
    done < "$f"
}
_grok_context() {  # print the active profile's CLAUDE.md and project memory index
    local d="${CLAUDE_CONFIG_DIR:-$HOME/.claude}" root slug m seen=""
    [ -f "$d/CLAUDE.md" ] && _grok_inline "$d/CLAUDE.md" 0
    root=$(git rev-parse --show-toplevel 2>/dev/null)
    for p in "$PWD" "$root"; do
        [ -n "$p" ] || continue
        slug="${p//[^a-zA-Z0-9]/-}"; m="$d/projects/$slug/memory/MEMORY.md"
        [[ "$seen" == *"|$slug|"* || ! -f "$m" ]] && continue
        seen+="|$slug|"
        print -r -- $'\n'"# Claude project memory index ($m)"
        print -r -- "Read-only background pointers. Read a linked file only when relevant, verify before relying on it."
        cat "$m"
    done
}
grok() {
    local -a e=()
    [ -n "${CLAUDE_CONFIG_DIR:-}" ] && e+=(GROK_CLAUDE_AGENTS_ENABLED=0 GROK_CLAUDE_RULES_ENABLED=0 GROK_CLAUDE_SKILLS_ENABLED=0 GROK_CLAUDE_HOOKS_ENABLED=0 GROK_CLAUDE_MCPS_ENABLED=0)
    case "${1:-}" in
        ""|-*) env "${e[@]}" GROK_CLAUDE_AGENTS_ENABLED=0 GROK_CLAUDE_RULES_ENABLED=0 grok --rules "$(_grok_context)" "$@" ;;  # interactive or flags
        *)     env "${e[@]}" grok "$@" ;;  # subcommand: personal keeps the native ~/.claude import, org gets none
    esac
}
# <<< grok-wrapper

# Windsurf/Devin CLI, only when installed
[[ -d "$HOME/.codeium/windsurf/bin" ]] && path=("$HOME/.codeium/windsurf/bin" $path)

#!/usr/bin/env python3
"""Sync hand-edited config between this repo and the live machine.

Modes:
  --status   report drift for every entry, change nothing (default)
  --restore  fresh machine: create symlinks, write copies/merges
  --push     repo -> machine (symlinks ensured, copies overwritten,
             merge targets deep-merged so accumulated live state survives)
  --pull     machine -> repo (copies pulled back, sensitive fields
             trimmed, iterm2 profile re-exported; merge targets are
             reported only -- never auto-pulled, or the noise we
             deliberately pruned from the template would come right back)
  --new-profile <org> [--dry-run]
             create ~/.claude-<org> for a ~/Work/<Org> directory: login,
             shared config, plugins, an isolated claude-mem data dir on
             its own ports, and the .env credential that keeps claude-mem
             off the default profile's login. Every step is skipped when
             already done, so re-running it is the way to audit a profile.

Stdlib only. Safe to re-run any mode; that repeatability is the test.
"""

import contextlib
import getpass
import io
import json
import math
import os
import plistlib
import re
import shutil
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[4]
HOME = Path.home()

# Files that install as a symlink: the repo copy IS the live file.
SYMLINKS = [
    (".zprofile", "~/.zprofile"),
    (".zshrc", "~/.zshrc"),
    (".vimrc", "~/.vimrc"),
    (".gitconfig", "~/.gitconfig"),
    (".gitignore_global", "~/.gitignore_global"),
]

# Same shape as SYMLINKS/MERGES, but applied once per Claude Code profile
# directory: the default ~/.claude plus any ~/.claude-<org> profile created
# for per-org account isolation (see .zshrc's chpwd hook). A fresh Mac has
# only ~/.claude, so --restore behaves exactly as before this existed.
CLAUDE_BASE_NAME = "CLAUDE.base.md"
CLAUDE_PROFILE_SYMLINKS = [
    # The shared personal base is only imported, never the profile's own
    # CLAUDE.md: claude-mem appends its per-tenant rules import to that file,
    # and through a shared symlink that write lands in every tenant (and the repo).
    (".claude/user/CLAUDE.md", CLAUDE_BASE_NAME),
    (".claude/user/RTK.md", "RTK.md"),
    (".claude/user/hooks", "hooks"),
]
# Skills exposed from ai-tools (per-skill relative links inside this dir). Only the
# default profile links it: org profiles stay empty so a work account never inherits
# personal tooling, and each work repo links what it needs from ai-tools itself.
CLAUDE_DEFAULT_ONLY_SYMLINKS = [
    (".claude/user/skills", "skills"),
]
CLAUDE_PROFILE_MERGES = [
    (".claude/user/settings.json", "settings.json"),
]


def claude_profile_dirs():
    """~/.claude plus any ~/.claude-<org> profile that actually matches a
    ~/Work/<org> directory -- not a blind ~/.claude-* glob, which would also
    catch unrelated dirs other tools own (e.g. claude-mem's ~/.claude-mem)."""
    default = [HOME / ".claude"]
    work = HOME / "Work"
    if not work.is_dir():
        return default
    orgs = sorted(p.name.lower() for p in work.iterdir() if p.is_dir())
    extra = [
        HOME / f".claude-{org}" for org in orgs if (HOME / f".claude-{org}").is_dir()
    ]
    return default + extra


ITERM2_DST_REL = "apps/iterm2/Wandercode.json"
ITERM2_DST = "~/Library/Application Support/iTerm2/DynamicProfiles/Wandercode.json"

# Files the owning app rewrites, so a plain copy in the direction it's used.
# iTerm2 is handled separately by sync_iterm2 (its repo copy is re-extracted
# from a binary plist, not just copied), so it isn't listed here.
COPIES = [
    (
        "apps/cursor/settings.json",
        "~/Library/Application Support/Cursor/User/settings.json",
    ),
    ("apps/cursor/mcp.json", "~/.cursor/mcp.json"),
    (
        "apps/sublime/Preferences.sublime-settings",
        "~/Library/Application Support/Sublime Text/Packages/User/"
        "Preferences.sublime-settings",
    ),
    ("apps/docker/daemon.json", "~/.docker/daemon.json"),
    # Codex's hook wiring, hand-authored the same way Claude Code's
    # settings.json hooks are. config.toml isn't tracked here: it mixes this
    # kind of hand-edited scalar with Codex's own accumulated state
    # (marketplaces/plugins/projects), the same category as Claude Code's
    # plugins/.claude.json -- see SKILL.md.
    ("apps/codex/hooks.json", "~/.codex/hooks.json"),
]

# Same shape as the app-rewritten list above, but the live file carries
# fields that must never reach a public repo (auth identity, caches).
# Pull drops them; push writes as-is.
TRIMMED_COPIES = [
    (
        "apps/cursor/cli-config.json",
        "~/.cursor/cli-config.json",
        {
            "authInfo",
            "privacyCache",
            "autoReviewAvailabilityCache",
            "serverConfigCache",
            "network",
        },
    ),
]

# Workgroups (which peers a Claude Code session opens) plus the profiles their
# members point at, which live outside the Wandercode one.
ITERM2_WORKGROUPS_REL = "apps/iterm2/workgroups.json"
ITERM2_WORKGROUPS_DST = (
    "~/Library/Application Support/iTerm2/DynamicProfiles/workgroup-profiles.json"
)
ITERM2_PLIST = Path("~/Library/Preferences/com.googlecode.iterm2.plist").expanduser()
ITERM2_PROFILE_GUID = "D3F7A1B2-3C4D-4E5F-8A9B-0C1D2E3F4A5B"

# App-level (not per-profile) iTerm2 preferences, applied through `defaults`
# so cfprefsd stays authoritative instead of a raw plist write racing a
# running iTerm2. Int-valued only for now (all keys tracked so far are);
# extend the type if a non-int key ever needs tracking.
ITERM2_APP_PREFS_REL = "apps/iterm2/app-prefs.json"
ITERM2_APP_PREFS_DOMAIN = "com.googlecode.iterm2"
# Keys tracked regardless of what's currently in the repo file, so a first
# --pull on a machine that has never had the template can still discover them.
ITERM2_APP_PREF_KEYS = ["TabStyleWithAutomaticOption"]  # Appearance > Theme


def canonical_json(data):
    """The one layout for Claude settings. Other apps (iTerm2's hook installer
    among them) rewrite the live file in their own JSON style, so a sync puts it
    back. Key order is kept."""
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def deep_merge(dest, src):
    """Recursively merge src into dest; src wins on conflicts, dest-only
    keys survive. Lists are unioned (dest first, then new src entries) so
    accumulated live-only entries (e.g. permission grants) aren't dropped.
    Neither input is mutated."""
    result = dict(dest)
    for key, value in src.items():
        if key in result and isinstance(result[key], dict) and isinstance(value, dict):
            result[key] = deep_merge(result[key], value)
        elif (
            key in result and isinstance(result[key], list) and isinstance(value, list)
        ):
            result[key] = result[key] + [v for v in value if v not in result[key]]
        else:
            result[key] = value
    return result


def drop_superseded_hooks(live, repo):
    """Live settings minus the user-owned hook groups the template re-declares
    by matcher, so an edited template hook replaces its old self instead of
    running twice next to it. iTerm2's groups and matchers the template does
    not mention are left alone."""
    live_hooks = live.get("hooks")
    if not live_hooks:
        return live
    kept = {}
    for event, groups in live_hooks.items():
        owned = {g.get("matcher") for g in repo.get("hooks", {}).get(event, [])}
        kept[event] = [
            g
            for g in groups
            if g.get("matcher") not in owned
            or any(
                ITERM2_HOOK_MARKER in h.get("command", "") for h in g.get("hooks", [])
            )
        ]
    return {**live, "hooks": kept}


def diff_paths(dest, src, prefix=""):
    """List dotted paths present in src whose value differs from dest."""
    out = []
    for key, value in src.items():
        path = f"{prefix}.{key}" if prefix else key
        if key not in dest:
            out.append(f"{path}: missing on the other side")
        elif isinstance(value, dict) and isinstance(dest[key], dict):
            out.extend(diff_paths(dest[key], value, path))
        elif dest[key] != value:
            out.append(f"{path}: differs")
    return out


def _selftest():
    base = {"a": 1, "b": {"c": 2, "d": 3}, "grants": ["live-only"]}
    override = {"b": {"c": 99}, "e": 5, "grants": ["template", "live-only"]}
    merged = deep_merge(base, override)
    assert merged == {
        "a": 1,
        "b": {"c": 99, "d": 3},
        "e": 5,
        "grants": ["live-only", "template"],
    }, merged
    assert base == {"a": 1, "b": {"c": 2, "d": 3}, "grants": ["live-only"]}, (
        "deep_merge mutated dest"
    )
    assert override == {"b": {"c": 99}, "e": 5, "grants": ["template", "live-only"]}, (
        "deep_merge mutated src"
    )
    assert diff_paths({"a": 1}, {"a": 1}) == []

    # Lint: the tracked settings template stays in the canonical layout.
    assert canonical_json({"a": "x/\u00e9"}) == '{\n  "a": "x/\u00e9"\n}\n'
    for src, _ in CLAUDE_PROFILE_MERGES:
        text = repo_path(src).read_text(encoding="utf-8")
        assert text == canonical_json(json.loads(text)), f"{src} is not canonical"

    # drop_superseded_hooks: an edited template group replaces its old self,
    # while iTerm2's groups and unrelated matchers survive the merge.
    old = {"hooks": [{"command": "old"}], "matcher": "Bash"}
    itm = {"hooks": [{"command": f"x/{ITERM2_HOOK_MARKER}"}], "matcher": "Bash"}
    other = {"hooks": [{"command": "mine"}], "matcher": "Edit"}
    new = {"hooks": [{"command": "new"}], "matcher": "Bash"}
    live = {"hooks": {"PreToolUse": [old, itm, other]}}
    repo = {"hooks": {"PreToolUse": [new]}}
    got = deep_merge(drop_superseded_hooks(live, repo), repo)["hooks"]["PreToolUse"]
    assert got == [itm, other, new], got

    # drop_legacy_skills_link removes only links into this repo's own skills.
    with tempfile.TemporaryDirectory() as tmp:
        t = Path(tmp)
        foreign = t / "other" / ".claude" / "skills"
        foreign.mkdir(parents=True)
        own_link, foreign_link = t / "own", t / "foreign"
        own_link.symlink_to(repo_path(".claude/user/skills"))
        foreign_link.symlink_to(foreign)
        drop_legacy_skills_link(own_link, "restore")
        drop_legacy_skills_link(foreign_link, "restore")
        assert not own_link.is_symlink() and foreign_link.is_symlink()
    assert diff_paths({"a": 1}, {"a": 2}) == ["a: differs"]

    # claude-mem tenant policy: drift detected, fixed, other keys untouched.
    with tempfile.TemporaryDirectory() as tmp:
        prof = Path(tmp) / ".claude-org"
        mem = Path(tmp) / ".claude-mem-org"
        mem.mkdir()
        (mem / "settings.json").write_text(json.dumps({"keep": "me"}))
        assert claude_mem_policy_drift(mem / "settings.json")
        sync_claude_mem_policy(prof, "push")
        fixed = json.loads((mem / "settings.json").read_text())
        assert fixed["keep"] == "me" and not claude_mem_policy_drift(
            mem / "settings.json"
        )

    # grok plugin policy: appended once, idempotent, other keys untouched,
    # a pre-existing [plugins] table is left for a human.
    with tempfile.TemporaryDirectory() as tmp:
        cfg = Path(tmp) / "config.toml"
        cfg.write_text('[ui]\ntheme = "auto"\n')
        sync_grok_plugin_policy("push", str(cfg))
        sync_grok_plugin_policy("push", str(cfg))
        out = cfg.read_text()
        assert out.count("[plugins]") == 1 and 'theme = "auto"' in out
        assert 'disabled = ["claude-mem"]' in out
        cfg.write_text('[plugins]\ndisabled = ["x"]\n')
        sync_grok_plugin_policy("push", str(cfg))
        assert cfg.read_text() == '[plugins]\ndisabled = ["x"]\n'

    # sync_claude_md: a shared symlink becomes a per-tenant file importing the
    # base, and a real file keeps what claude-mem appended.
    with tempfile.TemporaryDirectory() as tmp:
        prof = Path(tmp) / ".claude-org"
        prof.mkdir()
        (prof / "CLAUDE.md").symlink_to(repo_path(".claude/user/CLAUDE.md"))
        sync_claude_md(prof, "push")
        md = prof / "CLAUDE.md"
        assert not md.is_symlink() and CLAUDE_BASE_NAME in md.read_text()
        md.write_text(md.read_text() + "@/rules/MY-RULES.md\n")
        sync_claude_md(prof, "push")
        assert "@/rules/MY-RULES.md" in md.read_text()
        md.write_text("own notes\n")
        sync_claude_md(prof, "push")
        assert md.read_text().startswith("@") and "own notes" in md.read_text()

    # check_claude_mem_isolation against a throwaway HOME: the three states
    # it must tell apart "org shares the default's port/dir" from "isolated",
    # and report an org's own .env credential only when it carries a value.
    def isolation_report(org_settings, env_text=None):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / ".claude-mem").mkdir()
            (home / ".claude-mem" / "settings.json").write_text(
                json.dumps(
                    {
                        "CLAUDE_MEM_DATA_DIR": str(home / ".claude-mem"),
                        "CLAUDE_MEM_WORKER_PORT": str(CLAUDE_MEM_DEFAULT_WORKER_PORT),
                        "CLAUDE_MEM_SERVER_URL": f"http://127.0.0.1:{CLAUDE_MEM_DEFAULT_SERVER_PORT}",
                        "CLAUDE_MEM_SERVER_BETA_URL": f"http://127.0.0.1:{CLAUDE_MEM_DEFAULT_SERVER_PORT}",
                    }
                )
            )
            (home / ".claude-mem-org").mkdir()
            (home / ".claude-mem-org" / "settings.json").write_text(
                json.dumps(org_settings)
            )
            if env_text is not None:
                (home / ".claude-mem-org" / ".env").write_text(env_text)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                check_claude_mem_isolation(home)
            return out.getvalue()

    isolated = isolated_claude_mem_settings(
        {},
        Path("/x/.claude-mem-org"),
        str(CLAUDE_MEM_DEFAULT_WORKER_PORT + 1),
        str(CLAUDE_MEM_DEFAULT_WORKER_PORT + 1 + CLAUDE_MEM_SERVER_PORT_OFFSET),
    )
    shared = dict(isolated, CLAUDE_MEM_WORKER_PORT=str(CLAUDE_MEM_DEFAULT_WORKER_PORT))
    r = isolation_report(shared)
    assert "[LEAK RISK]" in r and "CLAUDE_MEM_WORKER_PORT" in r, r
    r = isolation_report(isolated)
    assert r.count("[isolated]") == 1 and "LEAK" not in r, r
    r = isolation_report(isolated, "ANTHROPIC_AUTH_TOKEN=sk-ant-oat01-test\n")
    assert ".env carries its own credential" in r and "LEAK" not in r, r
    r = isolation_report(isolated, "ANTHROPIC_API_KEY=\nANTHROPIC_AUTH_TOKEN=\n")
    assert ".env carries" not in r and "LEAK" not in r, r

    # check_model_overrides: flags the env var in a profile, passes when clean.
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp)
        (home / ".claude-org").mkdir()
        (home / ".claude-org" / "settings.json").write_text(
            '{"env": {"CLAUDE_CODE_SUBAGENT_MODEL": "sonnet"}}'
        )
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            check_model_overrides(home)
        assert "[LEAK RISK]" in out.getvalue(), out.getvalue()
        (home / ".claude-org" / "settings.json").write_text("{}")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            check_model_overrides(home)
        assert "LEAK" not in out.getvalue(), out.getvalue()

    # latest_model_ids: newest per family, dated IDs ignored.
    ids = latest_model_ids(
        b"claude-opus-4-8 claude-opus-5-5 claude-opus-4-20250514 claude-fable-5-1 claude-fable-5-2"
    )
    assert ids == {"claude-opus-5-5", "claude-fable-5-2"}, ids

    # --new-profile's pure parts: port blocks skip whatever any profile uses,
    # and the isolated settings touch exactly the six colliding keys.
    d, off = CLAUDE_MEM_DEFAULT_WORKER_PORT, CLAUDE_MEM_SERVER_PORT_OFFSET
    free = lambda p: True  # noqa: E731 -- no real sockets in the selftest
    assert allocate_claude_mem_ports(set(), set(), free) == (
        str(d + 1),
        str(d + 1 + off),
    )
    assert allocate_claude_mem_ports({str(d + 1)}, set(), free) == (
        str(d + 2),
        str(d + 2 + off),
    )
    assert allocate_claude_mem_ports(set(), {str(d + 1 + off)}, free) == (
        str(d + 2),
        str(d + 2 + off),
    )
    assert allocate_claude_mem_ports(set(), set(), lambda p: p != d + 1) == (
        str(d + 2),
        str(d + 2 + off),
    )
    assert allocate_claude_mem_ports(set(), set(), lambda p: p != d + 1 + off) == (
        str(d + 2),
        str(d + 2 + off),
    )
    # ten orgs allocate ten distinct pairs with no overlap between worker and server sides
    used_w, used_s, seen = set(), set(), set()
    for _ in range(10):
        w_, s_ = allocate_claude_mem_ports(used_w, used_s, free)
        assert w_ not in seen and s_ not in seen, (w_, s_, seen)
        seen.update({w_, s_})
        used_w.add(w_)
        used_s.add(s_)
    w, srv = str(d + 1), str(d + 1 + off)
    s = isolated_claude_mem_settings(
        {
            "CLAUDE_MEM_CONTEXT_OBSERVATIONS": "m",
            "CLAUDE_MEM_WORKER_PORT": str(CLAUDE_MEM_DEFAULT_WORKER_PORT),
        },
        Path("/h/.claude-mem-org"),
        w,
        srv,
    )
    assert s["CLAUDE_MEM_CONTEXT_OBSERVATIONS"] == "m"
    assert s["CLAUDE_MEM_MODEL"] == "haiku" and s["CLAUDE_MEM_WORKER_PORT"] == w
    assert s["CLAUDE_MEM_DATA_DIR"] == "/h/.claude-mem-org"
    assert s["CLAUDE_MEM_QUEUE_REDIS_PREFIX"] == f"claude_mem_{w}"
    assert (
        s["CLAUDE_MEM_TRANSCRIPTS_CONFIG_PATH"]
        == "/h/.claude-mem-org/transcript-watch.json"
    )
    assert (
        s["CLAUDE_MEM_SERVER_URL"]
        == s["CLAUDE_MEM_SERVER_BETA_URL"]
        == f"http://127.0.0.1:{srv}"
    )
    assert CLAUDE_MEM_CRED_RE.search(
        "ANTHROPIC_AUTH_TOKEN=sk-x\n"
    ) and not CLAUDE_MEM_CRED_RE.search(
        "ANTHROPIC_AUTH_TOKEN=\n# ANTHROPIC_API_KEY=y\n"
    )
    # The registry is whatever settings.json files exist, minus the profile
    # being (re)built, with claude-mem's defaults filled in for missing keys.
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp)
        for name, body in (
            (
                "a",
                {
                    "CLAUDE_MEM_WORKER_PORT": "40000",
                    "CLAUDE_MEM_SERVER_URL": "http://127.0.0.1:40200",
                },
            ),
            ("b", {}),
            ("self", {"CLAUDE_MEM_WORKER_PORT": "1"}),
        ):
            (home / f".claude-mem-{name}").mkdir()
            (home / f".claude-mem-{name}" / "settings.json").write_text(
                json.dumps(body)
            )
        uw, us = used_claude_mem_ports(home, exclude=home / ".claude-mem-self")
        assert uw == {"40000", str(CLAUDE_MEM_DEFAULT_WORKER_PORT)}, uw
        assert us == {"40200", str(CLAUDE_MEM_DEFAULT_SERVER_PORT)}, us
    # iTerm2 profile sync: the comparison, merge and portability helpers.
    assert _same(1, 1.0) and _same(0.062745101749897, 0.06274510174989698)
    assert not _same(1, 2) and not _same(True, 1) and _same(True, True)
    assert not _same({"a": 1}, {"a": 1, "b": 2}) and not _same([1], [1, 2])
    assert _same({"a": [{"b": 1}]}, {"a": [{"b": 1.0}]})
    repo = {"x": 1.0, "n": {"y": 2, "gone": 3}, "z": 4}
    live = {"z": 4.0, "x": 1, "n": {"y": 5}, "new": {"k": [1]}}
    kept = _keep_repo_form(repo, live)
    assert kept == {"x": 1.0, "n": {"y": 5}, "z": 4, "new": {"k": [1]}}, kept
    assert list(kept) == ["x", "n", "z", "new"], "repo key order not kept"
    assert repr(kept["x"]) == "1.0" and repr(kept["z"]) == "4", kept
    tree = {"a": f"{HOME}/x", "b": [f"cd {HOME}", 3], "c": {"d": "plain"}}
    assert _portable(tree) == {
        "a": "$HOME/x",
        "b": ["cd $HOME", 3],
        "c": {"d": "plain"},
    }
    assert _unportable(_portable(tree)) == tree
    assert _json_safe({"a": [1, 2.5, True, None, "s"]}) == {
        "a": [1, 2.5, True, None, "s"]
    }
    for bad in (b"blob", {"k": [b"blob"]}):
        try:
            _json_safe({"Some Key": bad})
        except TypeError as e:
            assert "Some Key" in str(e), e
        else:
            raise AssertionError("_json_safe let a non-JSON value through")
    # push guard: repo ahead of a known committed live state pushes; live UI
    # edits the repo never saw, or no history at all, do not.
    v1, v2, edited = {"a": 1}, {"a": 2}, {"a": 9}
    assert _push_decision([v2, v1], v2, v2) == "in sync"
    assert _push_decision([v2, v1], v1, v2) == "push"  # repo moved on
    assert _push_decision([v2, v1], edited, v2) == "skip"  # unpulled live edit
    assert _push_decision([], v1, v2) == "skip"  # no history to judge
    # The hook filter removes iTerm2's hook, never a sibling in its group.
    it = {"type": "command", "command": f"{HOME}/{ITERM2_HOOK_MARKER}"}
    mine = {"type": "command", "command": "/x/mine.sh"}
    st = {
        "hooks": {
            "Stop": [{"hooks": [it]}],
            "Pre": [{"matcher": "B", "hooks": [it, mine]}],
            "Post": [{"hooks": [mine]}],
        },
        "other": 1,
    }
    assert _without_iterm_hooks(st) == {
        "hooks": {
            "Pre": [{"matcher": "B", "hooks": [mine]}],
            "Post": [{"hooks": [mine]}],
        },
        "other": 1,
    }
    assert _without_iterm_hooks({"other": 1}) == {"other": 1}
    print("selftest ok")


def repo_path(rel):
    return REPO_ROOT / rel


def home_path(rel):
    return Path(rel).expanduser()


def ensure_parent(path):
    path.parent.mkdir(parents=True, exist_ok=True)


def backup_if_real_file(path):
    if path.exists() and not path.is_symlink():
        backup = path.with_name(path.name + ".pre-config-sync.bak")
        n = 1
        while backup.exists():
            backup = path.with_name(f"{path.name}.pre-config-sync.bak.{n}")
            n += 1
        print(f"  backing up existing {path} -> {backup}")
        shutil.move(str(path), str(backup))


def sync_symlink(src_rel, dst_rel, mode):
    src = repo_path(src_rel)
    dst = home_path(dst_rel)
    if mode == "status":
        if dst.is_symlink() and dst.resolve() == src.resolve():
            print(f"[symlink ok]   {dst_rel}")
        elif dst.is_symlink():
            print(
                f"[broken link]  {dst_rel} (wrong or dangling target, --restore will fix)"
            )
        elif not dst.exists():
            print(f"[missing]      {dst_rel} (not yet linked)")
        else:
            print(f"[not a link]   {dst_rel} (real file, --restore will back it up)")
        return
    if mode == "pull":
        return  # nothing to pull, it's the same inode as the repo file
    # restore / push: idempotent link creation
    backup_if_real_file(dst)
    ensure_parent(dst)
    if dst.is_symlink() or dst.exists():
        dst.unlink()
    dst.symlink_to(src)
    print(f"  linked {dst_rel} -> {src_rel}")


def sync_copy(src_rel, dst_rel, mode):
    src = repo_path(src_rel)
    dst = home_path(dst_rel)
    if mode == "status":
        if not dst.exists():
            print(f"[missing]      {dst_rel}")
        elif not src.exists():
            print(f"[missing src]  {dst_rel} (repo file gone, check COPIES)")
        elif src.read_bytes() == dst.read_bytes():
            print(f"[in sync]      {dst_rel}")
        else:
            print(f"[differs]      {dst_rel}")
        return
    if mode in ("restore", "push"):
        if dst.exists() and dst.read_bytes() != src.read_bytes():
            backup_if_real_file(dst)  # live edits made in the app survive a push
        ensure_parent(dst)
        shutil.copy2(src, dst)
        print(f"  wrote {dst_rel}")
    elif mode == "pull":
        if not dst.exists():
            print(f"  skip {src_rel}: nothing live to pull")
            return
        ensure_parent(src)
        shutil.copy2(dst, src)
        print(f"  pulled {dst_rel} -> {src_rel}")


def sync_trimmed(src_rel, dst_rel, drop_keys, mode):
    src = repo_path(src_rel)
    dst = home_path(dst_rel)
    if mode == "status":
        if not dst.exists():
            print(f"[missing]      {dst_rel}")
            return
        live = json.loads(dst.read_text())
        for k in drop_keys:
            live.pop(k, None)
        repo_json = json.loads(src.read_text()) if src.exists() else {}
        print(
            f"[{'in sync' if live == repo_json else 'differs'}]      "
            f"{dst_rel} (trimmed compare)"
        )
        return
    if mode in ("restore", "push"):
        sync_copy(src_rel, dst_rel, mode)
        return
    if mode == "pull":
        if not dst.exists():
            print(f"  skip {src_rel}: nothing live to pull")
            return
        live = json.loads(dst.read_text())
        for k in drop_keys:
            live.pop(k, None)
        ensure_parent(src)
        src.write_text(json.dumps(live, indent=2) + "\n")
        print(
            f"  pulled {dst_rel} -> {src_rel} (dropped {', '.join(sorted(drop_keys))})"
        )


# Marks the hook commands iTerm2's Claude Code integration installs.
ITERM2_HOOK_MARKER = ".config/iterm2/cc-status"


def _without_iterm_hooks(settings):
    """Live settings minus the hooks iTerm2's Claude Code integration installs.

    iTerm2 re-installs them itself (its cc-status helper lives inside the app
    bundle, reached via an absolute ~/.config path), so they don't belong in
    the template and would otherwise show as permanent drift. Filters single
    hooks, not whole matcher groups: a group iTerm2 shares with one of the
    user's own hooks keeps the user's hook, so real drift there still shows.
    """
    hooks = settings.get("hooks")
    if not hooks:
        return settings
    kept = {}
    for event, groups in hooks.items():
        survivors = []
        for group in groups:
            own = [
                h
                for h in group.get("hooks", [])
                if ITERM2_HOOK_MARKER not in h.get("command", "")
            ]
            if own or not group.get("hooks"):
                survivors.append({**group, "hooks": own} if own else group)
        if survivors:
            kept[event] = survivors
    return {**settings, "hooks": kept}


def sync_merge(src_rel, dst_rel, mode):
    src = repo_path(src_rel)
    dst = home_path(dst_rel)
    repo_json = json.loads(src.read_text()) if src.exists() else {}
    if mode == "status":
        if not dst.exists():
            print(f"[missing]      {dst_rel}")
            return
        text = dst.read_text(encoding="utf-8")
        if text != canonical_json(json.loads(text)):
            print(f"[format]       {dst_rel} (not canonical JSON, --push rewrites it)")
        live_json = _without_iterm_hooks(json.loads(text))
        diffs = diff_paths(live_json, repo_json)
        if not diffs:
            print(f"[in sync]      {dst_rel}")
        else:
            print(f"[differs]      {dst_rel}:")
            for d in diffs:
                print(f"                 {d}")
        return
    if mode in ("restore", "push"):
        live_json = json.loads(dst.read_text()) if dst.exists() else {}
        merged = deep_merge(drop_superseded_hooks(live_json, repo_json), repo_json)
        ensure_parent(dst)
        dst.write_text(canonical_json(merged), encoding="utf-8")
        print(f"  merged repo values into {dst_rel} (live-only keys preserved)")
    elif mode == "pull":
        if not dst.exists():
            print(f"  skip {src_rel}: nothing live to pull")
            return
        live_json = _without_iterm_hooks(json.loads(dst.read_text()))
        diffs = diff_paths(repo_json, live_json)
        if diffs:
            print(f"  NOT auto-pulled ({dst_rel} differs from the template):")
            for d in diffs:
                print(f"    {d}")
            print(
                "  review by hand -- pulling automatically would re-add "
                "the noise the template deliberately strips."
            )
        else:
            print(f"  {dst_rel} matches the template, nothing to pull")


# Keys iTerm2 writes into its own plist entry for a dynamic profile. They're
# machine-specific (an absolute path) or re-set by iTerm2 on every load, so
# carrying them into the repo only adds noise that fails the home-path CI check.
ITERM2_MACHINE_KEYS = {"Dynamic Profile Filename", "Is Dynamic Profile"}


def _portable(value):
    """Replace the real home directory with $HOME in every nested string."""
    if isinstance(value, str):
        return value.replace(str(HOME), "$HOME")
    if isinstance(value, list):
        return [_portable(v) for v in value]
    if isinstance(value, dict):
        return {k: _portable(v) for k, v in value.items()}
    return value


def _unportable(value):
    """Inverse of _portable, applied on the way onto a machine: iTerm2 does
    not expand $HOME in dynamic profile values, so a literal one would be
    handed to chdir as is.

    ponytail: a profile string that already held a literal $HOME on the
    source machine comes back expanded, so the round trip is exact only for
    values _portable produced. Add an escape if a profile ever needs a real
    literal $HOME.
    """
    if isinstance(value, str):
        return value.replace("$HOME", str(HOME))
    if isinstance(value, list):
        return [_unportable(v) for v in value]
    if isinstance(value, dict):
        return {k: _unportable(v) for k, v in value.items()}
    return value


def _json_safe(value, path=""):
    """value unchanged if plain JSON data, else TypeError naming where. A
    plist <data> or <date> would otherwise be stringified into the repo copy
    and fed back to iTerm2 as garbage."""
    if isinstance(value, dict):
        for k, v in value.items():
            _json_safe(v, f"{path}.{k}")
    elif isinstance(value, list):
        for i, v in enumerate(value):
            _json_safe(v, f"{path}[{i}]")
    elif value is not None and not isinstance(value, (str, int, float, bool)):
        raise TypeError(
            f"{path or 'profile'} is a {type(value).__name__}, which "
            "JSON can't carry; teach sync.py about it before pulling"
        )
    return value


def _iterm2_live_profile():
    """(profile, reason): the Wandercode profile as iTerm2 holds it in its
    plist, made portable; or (None, why there is nothing to export).

    The plist is the only complete copy: with Rewritable set, the file under
    DynamicProfiles/ shrinks to a stub, so it can't be the pull source.
    Denylist rather than allowlist, so keys future iTerm2 releases add flow
    through without touching this script. Revisit if a release makes that
    file complete again: a plain two-way copy would then be enough.
    """
    if not ITERM2_PLIST.exists():
        return None, "no local iTerm2 preferences to export from"
    with open(ITERM2_PLIST, "rb") as f:
        profiles = plistlib.load(f).get("New Bookmarks", [])
    profile = next((p for p in profiles if p.get("Name") == "Wandercode"), None)
    if profile is None:
        return None, (
            "no profile named 'Wandercode' in the local plist -- "
            "rename your profile first, or this would overwrite the "
            "template with the wrong one"
        )
    profile = _portable(
        {k: v for k, v in profile.items() if k not in ITERM2_MACHINE_KEYS}
    )
    profile["Guid"] = ITERM2_PROFILE_GUID
    try:
        return _json_safe(profile), None
    except TypeError as e:
        return None, str(e)


def _same(a, b):
    """Equality that shrugs off float re-serialization (0.0627451017499 vs
    0.06274510174989698) and int-vs-float, which iTerm2 flips on its own."""
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(_same(a[k], b[k]) for k in a)
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(_same(x, y) for x, y in zip(a, b))
    if isinstance(a, bool) or isinstance(b, bool):
        return a is b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return math.isclose(a, b, rel_tol=1e-9, abs_tol=1e-12)
    return a == b


def _keep_repo_form(repo, live):
    """live's content, spelled like repo wherever the two are equivalent, so
    the git diff shows only real changes (key order and number format)."""
    if _same(repo, live):
        return repo
    if isinstance(repo, dict) and isinstance(live, dict):
        out = {k: _keep_repo_form(repo[k], live[k]) for k in repo if k in live}
        out.update({k: v for k, v in live.items() if k not in out})
        return out
    return live


def _iterm2_repo_profile():
    src = repo_path(ITERM2_DST_REL)
    if not src.exists():
        return None
    return json.loads(src.read_text())["Profiles"][0]


def _iterm2_history(rel=ITERM2_DST_REL, pick=lambda doc: doc["Profiles"][0], limit=50):
    """Committed versions of a repo file, newest first. Empty when git
    or the history is unavailable (fresh download without .git, new file)."""

    def git(*args):
        return subprocess.run(
            ["git", "-C", str(REPO_ROOT), *args], capture_output=True, text=True
        )

    log = git("log", f"-n{limit}", "--format=%H", "--", rel)
    versions = []
    for sha in log.stdout.split() if log.returncode == 0 else []:
        shown = git("show", f"{sha}:{rel}")
        try:
            versions.append(pick(json.loads(shown.stdout)))
        except (ValueError, KeyError, IndexError):
            continue
    return versions


def _push_decision(history, live, repo):
    """ "in sync", "push" or "skip" for --push.

    A two-way compare can't say which side moved. Git history can: a live
    profile equal to some committed version is a known older state, so the
    repo is ahead and pushing loses nothing. A live profile matching nothing
    committed holds UI edits (Rewritable writes them) the repo never saw, and
    a blind push would destroy them. No history means no way to tell: skip.
    """
    if _same(live, repo):
        return "in sync"
    return "push" if any(_same(live, v) for v in history) else "skip"


def _iterm2_deploy(dst_rel):
    """Write the repo profile onto the machine with $HOME expanded back."""
    src = repo_path(ITERM2_DST_REL)
    dst = home_path(dst_rel)
    ensure_parent(dst)
    dst.write_text(
        json.dumps(_unportable(json.loads(src.read_text())), indent=2) + "\n"
    )
    print(f"  wrote {dst_rel}")


def sync_iterm2(mode):
    repo = _iterm2_repo_profile()
    if mode == "status":
        live, why = _iterm2_live_profile()
        if not home_path(ITERM2_DST).exists():
            print(f"[missing]      {ITERM2_DST}")
        elif repo is None:
            print(f"[missing src]  {ITERM2_DST_REL} (repo file gone)")
        elif live is None:
            print(f"[skip]         iterm2 profile ({why})")
        else:
            # Parsed compare, not bytes: the plist stores 1 where the repo
            # has 1.0, and the live file is a stub.
            state = "in sync" if _same(live, repo) else "differs"
            print(f"[{state}]      iterm2 profile (live plist vs {ITERM2_DST_REL})")
        return
    if mode == "pull":
        live, why = _iterm2_live_profile()
        if live is None:
            print(f"  skip iterm2: {why}")
        elif repo is not None and _same(live, repo):
            print(f"  {ITERM2_DST_REL} matches the live profile, nothing to pull")
        else:
            # Keep the repo's key order and number formatting for unchanged
            # values, so the git diff shows only what really changed.
            out_path = repo_path(ITERM2_DST_REL)
            ensure_parent(out_path)
            out_path.write_text(
                json.dumps({"Profiles": [_keep_repo_form(repo or {}, live)]}, indent=2)
                + "\n"
            )
            print(f"  pulled iTerm2 profile 'Wandercode' -> {ITERM2_DST_REL}")
        return
    if repo is None:
        print(f"  skip {ITERM2_DST_REL}: repo file gone")
    elif mode == "restore":
        _iterm2_deploy(ITERM2_DST)
    elif mode == "push":
        live, _ = _iterm2_live_profile()
        if live is None or not home_path(ITERM2_DST).exists():
            _iterm2_deploy(ITERM2_DST)  # nothing live to protect
            return
        decision = _push_decision(_iterm2_history(), live, repo)
        if decision == "in sync":
            print(f"  {ITERM2_DST_REL} matches the live profile, nothing to push")
        elif decision == "push":
            _iterm2_deploy(ITERM2_DST)
        else:
            print(
                f"  skip {ITERM2_DST_REL}: the live profile has changes the repo "
                "never saw (or there is no git history to tell). --pull to keep "
                "them, --restore to overwrite with the repo's."
            )


def _iterm2_plist():
    if not ITERM2_PLIST.exists():
        return {}
    with open(ITERM2_PLIST, "rb") as f:
        return plistlib.load(f)


def _iterm2_live_workgroups():
    """The workgroups and the profiles their members use, made portable, or
    None when this machine has no workgroups."""
    plist = _iterm2_plist()
    if "Workgroups" not in plist:
        return None
    groups = json.loads(plist["Workgroups"])
    wanted = {s.get("profileGUID") for g in groups for s in g["sessions"]}
    profiles = [
        {k: v for k, v in p.items() if k not in ITERM2_MACHINE_KEYS}
        for p in plist.get("New Bookmarks", [])
        if p.get("Guid") in wanted - {ITERM2_PROFILE_GUID}
    ]
    return _portable(_json_safe({"Workgroups": groups, "Profiles": profiles}))


def _defaults_write_data(key, value):
    subprocess.run(
        ["defaults", "write", ITERM2_APP_PREFS_DOMAIN, key, "-data", value.hex()],
        check=True,
    )


def _iterm2_deploy_workgroups(repo):
    state = _unportable(repo)
    _defaults_write_data("Workgroups", json.dumps(state["Workgroups"]).encode())
    # A dynamic profile reusing a regular profile's Guid makes iTerm2 warn
    # about duplicates, so only supply the ones this machine doesn't own.
    owned = {
        p.get("Guid")
        for p in _iterm2_plist().get("New Bookmarks", [])
        if "Dynamic Profile Filename" not in p
    }
    missing = [p for p in state["Profiles"] if p["Guid"] not in owned]
    if missing:
        dst = home_path(ITERM2_WORKGROUPS_DST)
        ensure_parent(dst)
        dst.write_text(json.dumps({"Profiles": missing}, indent=2) + "\n")
    print("  wrote iterm2 workgroups (quit and reopen iTerm2 to pick up)")


def sync_iterm2_workgroups(mode):
    src = repo_path(ITERM2_WORKGROUPS_REL)
    repo = json.loads(src.read_text()) if src.exists() else None
    live = _iterm2_live_workgroups()
    if mode == "pull":
        if live is None:
            print("  skip iterm2 workgroups: none on this machine")
        elif repo is not None and _same(live, repo):
            print(f"  {ITERM2_WORKGROUPS_REL} matches, nothing to pull")
        else:
            ensure_parent(src)
            src.write_text(json.dumps(live, indent=2, sort_keys=True) + "\n")
            print(f"  pulled iterm2 workgroups -> {ITERM2_WORKGROUPS_REL}")
    elif repo is None:
        print(f"[missing src]  {ITERM2_WORKGROUPS_REL} (repo file gone)")
    elif mode == "status":
        state = "in sync" if live is not None and _same(live, repo) else "differs"
        print(
            f"[{state}]      iterm2 workgroups (live plist vs {ITERM2_WORKGROUPS_REL})"
        )
    elif mode == "restore" or live is None:
        _iterm2_deploy_workgroups(repo)
    else:
        history = _iterm2_history(ITERM2_WORKGROUPS_REL, pick=lambda doc: doc)
        decision = _push_decision(history, live, repo)
        if decision == "push":
            _iterm2_deploy_workgroups(repo)
        elif decision == "skip":
            print(
                f"  skip {ITERM2_WORKGROUPS_REL}: live workgroups have changes the "
                "repo never saw. --pull to keep them, --restore to overwrite."
            )
        else:
            print(f"  {ITERM2_WORKGROUPS_REL} matches, nothing to push")


def _defaults_read_int(domain, key):
    result = subprocess.run(
        ["defaults", "read", domain, key], capture_output=True, text=True
    )
    return int(result.stdout.strip()) if result.returncode == 0 else None


def sync_iterm2_app_prefs(mode):
    src = repo_path(ITERM2_APP_PREFS_REL)
    repo_prefs = json.loads(src.read_text()) if src.exists() else {}
    if mode == "status":
        for key in ITERM2_APP_PREF_KEYS:
            value = repo_prefs.get(key)
            live = _defaults_read_int(ITERM2_APP_PREFS_DOMAIN, key)
            state = "in sync" if live == value else "differs"
            print(f"[{state}]      iterm2 app pref {key} (repo={value} live={live})")
        return
    if mode in ("restore", "push"):
        for key in ITERM2_APP_PREF_KEYS:
            if key not in repo_prefs:
                continue
            subprocess.run(
                [
                    "defaults",
                    "write",
                    ITERM2_APP_PREFS_DOMAIN,
                    key,
                    "-int",
                    str(repo_prefs[key]),
                ],
                check=True,
            )
        if repo_prefs:
            print(
                f"  wrote iterm2 app prefs: {', '.join(repo_prefs)} "
                "(quit and reopen iTerm2 to pick up)"
            )
    elif mode == "pull":
        live_prefs = {
            k: _defaults_read_int(ITERM2_APP_PREFS_DOMAIN, k)
            for k in ITERM2_APP_PREF_KEYS
        }
        live_prefs = {k: v for k, v in live_prefs.items() if v is not None}
        if not live_prefs:
            print(f"  skip {ITERM2_APP_PREFS_REL}: nothing live to pull")
            return
        ensure_parent(src)
        src.write_text(json.dumps(live_prefs, indent=2) + "\n")
        print(f"  pulled iterm2 app prefs -> {ITERM2_APP_PREFS_REL}")


def check_claude_mem_isolation(home=HOME):
    """Status-only: an org's ~/.claude-mem-<org>/settings.json must not still
    point at the default profile's data dir/port, or its worker silently
    shares data and billing with the default profile instead of isolating
    (confirmed live 2026-08-28 -- see SKILL.md step 7's claude-mem block).
    Not a sync target itself (claude-mem, not this repo, owns these files),
    just a tripwire so the leak is visible in --status instead of silent.
    `home` is injectable so --selftest can drive it."""
    default_settings = home / ".claude-mem" / "settings.json"
    if not default_settings.exists():
        return
    default = json.loads(default_settings.read_text())
    shared_keys = [
        "CLAUDE_MEM_DATA_DIR",
        "CLAUDE_MEM_WORKER_PORT",
        "CLAUDE_MEM_SERVER_URL",
        "CLAUDE_MEM_SERVER_BETA_URL",
    ]
    org_dirs = [
        d for d in sorted(home.glob(".claude-mem-*")) if (d / "settings.json").exists()
    ]
    # No Keychain check here: on claude-mem 14.x an org worker reads its
    # own profile's hashed Keychain entry, never the default login, unless
    # it was spawned without that profile's config dir -- which only the live
    # worker can tell, so the pid-guard hook checks it per prompt instead.
    # A credential in <data-dir>/.env skips that Keychain lookup altogether.
    cred_re = CLAUDE_MEM_CRED_RE
    for org_dir in org_dirs:
        org = json.loads((org_dir / "settings.json").read_text())
        clashes = [k for k in shared_keys if org.get(k) == default.get(k)]
        worker, server = claude_mem_ports(org_dir / "settings.json")
        if clashes:
            print(
                f"[LEAK RISK]    {org_dir.name}/settings.json shares "
                f"{', '.join(clashes)} with the default profile -- fix "
                f"per SKILL.md step 7's claude-mem isolation block"
            )
        else:
            print(
                f"[isolated]     {org_dir.name}/settings.json "
                f"(worker port {worker}, server port {server})"
            )
        env_file = org_dir / ".env"
        if env_file.exists() and cred_re.search(env_file.read_text()):
            print(
                f"[isolated]     {org_dir.name}/.env carries its own credential "
                f"(claude-mem's Keychain lookup skipped)"
            )
        else:
            print(
                f"[note]         {org_dir.name}/.env has no credential -- "
                f"relies on the profile's own login (14.x); re-run "
                f"--new-profile to pin it"
            )


CLAUDE_MEM_CRED_RE = re.compile(
    r"^(ANTHROPIC_API_KEY|ANTHROPIC_AUTH_TOKEN|ANTHROPIC_BASE_URL)=.+", re.MULTILINE
)

# claude-mem derives its default ports from the OS uid, not from the data
# dir -- so every profile on one machine computes the same pair, which is
# the root of the collision --new-profile exists to prevent. Same formulas
# as worker-service.cjs; the pid-guard hook repeats the worker one in shell.
_UID = os.getuid() if hasattr(os, "getuid") else 77
CLAUDE_MEM_DEFAULT_WORKER_PORT = 37700 + _UID % 100
CLAUDE_MEM_DEFAULT_SERVER_PORT = 37877 + _UID % 100
# An org's server-mode port is its worker port plus this, so one number per
# profile is enough to know both. The registry of who has which port is the
# set of ~/.claude-mem*/settings.json files -- there is no separate list.
CLAUDE_MEM_SERVER_PORT_OFFSET = 200


def _port_bindable(port):
    with socket.socket() as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def claude_mem_ports(settings_path):
    """(worker, server) port strings a profile's claude-mem settings claim;
    missing keys fall back to claude-mem's own uid-derived defaults."""
    d = json.loads(settings_path.read_text())
    worker = d.get("CLAUDE_MEM_WORKER_PORT") or str(CLAUDE_MEM_DEFAULT_WORKER_PORT)
    server = (
        d.get("CLAUDE_MEM_SERVER_URL") or f":{CLAUDE_MEM_DEFAULT_SERVER_PORT}"
    ).rsplit(":", 1)[-1]
    return worker, server


def allocate_claude_mem_ports(used_worker, used_server, bindable=_port_bindable):
    """Lowest worker port above the default that no profile claims and
    nothing on this machine currently binds, with its server port checked
    the same way. Sequential, so it scales to as many orgs as there are
    ports; `--status` lists the result per profile."""
    port = CLAUDE_MEM_DEFAULT_WORKER_PORT + 1
    while port + CLAUDE_MEM_SERVER_PORT_OFFSET < 65535:
        worker, server = str(port), str(port + CLAUDE_MEM_SERVER_PORT_OFFSET)
        if (
            worker not in used_worker
            and server not in used_server
            and worker not in used_server
            and server not in used_worker
            and bindable(port)
            and bindable(port + CLAUDE_MEM_SERVER_PORT_OFFSET)
        ):
            return worker, server
        port += 1
    raise SystemExit("no free claude-mem port pair left")


# Billing/credential policy every tenant (personal and each org) gets, so a
# run that hits quota or loses its credential waits instead of silently
# switching to another Claude account or provider. claude-mem 15.x defaults the
# quota fallback to "claude", i.e. a different login than the tenant's own.
# Auth stays "subscription": the tenant's own login (default profile) or its
# .env setup-token (orgs). Credential fallback ("" = Off) never uses the
# fallback API key. Ports/data dirs are per tenant and set at --new-profile.
CLAUDE_MEM_TENANT_POLICY = {
    "CLAUDE_MEM_PROVIDER": "claude",
    "CLAUDE_MEM_CLAUDE_AUTH_METHOD": "subscription",
    "CLAUDE_MEM_QUOTA_FALLBACK_PROVIDER": "off",
    "CLAUDE_MEM_QUOTA_FALLBACK_AUTH_METHOD": "",
    # Observer calls fire once per tool call, so the cheapest model on every
    # tier keeps background memory work from draining the subscription.
    "CLAUDE_MEM_MODEL": "haiku",
    "CLAUDE_MEM_TIER_SIMPLE_MODEL": "haiku",
    "CLAUDE_MEM_TIER_FAST_MODEL": "haiku",
    "CLAUDE_MEM_TIER_SMART_MODEL": "haiku",
}


def claude_mem_policy_drift(settings_path):
    """Policy keys whose live value differs from CLAUDE_MEM_TENANT_POLICY."""
    live = _load_settings(settings_path)
    return {
        k: live.get(k) for k, v in CLAUDE_MEM_TENANT_POLICY.items() if live.get(k) != v
    }


def _load_settings(path):
    """settings.json as a dict, or None when unreadable or not an object."""
    try:
        live = json.loads(path.read_text())
    except (json.JSONDecodeError, OSError):
        return None
    return live if isinstance(live, dict) else None


def sync_claude_mem_policy(profile_dir, mode):
    """Enforce the tenant policy on one profile's claude-mem settings.json,
    leaving every other (accumulated) key alone. Takes effect on worker restart."""
    path = claude_mem_dir(profile_dir) / "settings.json"
    if not path.exists():
        if mode == "status":
            print(
                f"{'[no settings]':<15}{path} (re-run --push after claude-mem's first start)"
            )
        return
    if _load_settings(path) is None:
        print(f"{'[unreadable]':<15}{path} (not a JSON object, policy skipped)")
        return
    drift = claude_mem_policy_drift(path)
    if mode == "status":
        label = "policy ok" if not drift else "policy drift"
        print(
            f"{'[' + label + ']':<15}{path}"
            + (f" ({', '.join(drift)}; --push fixes)" if drift else "")
        )
    elif mode in ("restore", "push") and drift:
        live = _load_settings(path)
        live.update(CLAUDE_MEM_TENANT_POLICY)
        path.write_text(json.dumps(live, indent=2) + "\n")
        print(f"  set claude-mem policy in {path} (restart its worker to apply)")


# Grok imports Claude Code plugins (enabledPlugins in ~/.claude/settings.json),
# which loaded claude-mem's hooks into grok sessions: every grok tool call then
# ran a Claude observer turn on whichever login the worker spawned under.
# claude-mem is Claude-specific, so grok never gets it. A bare name in
# [plugins] disabled beats Claude's enabledPlugins. shortcut: line-based TOML
# edit that only appends the table when absent; upgrade to a TOML writer if
# more grok keys need managing.
GROK_CONFIG = "~/.grok/config.toml"
GROK_PLUGIN_POLICY = '[plugins]\ndisabled = ["claude-mem"]\n'


def sync_grok_plugin_policy(mode, dst_rel=GROK_CONFIG):
    """Keep claude-mem disabled in grok's config.toml, leaving the rest of the
    installer-managed file alone."""
    path = home_path(dst_rel)
    if not path.exists():
        if mode == "status":
            print(f"{'[no grok]':<15}{path} (grok not installed, policy skipped)")
        return
    text = path.read_text()
    if re.search(r'^disabled\s*=\s*\[[^\]]*"claude-mem"', text, re.M):
        if mode == "status":
            print(f"{'[policy ok]':<15}{path} (claude-mem disabled in grok)")
    elif re.search(r"^\[plugins\]", text, re.M):
        print(
            f"{'[needs hand]':<15}{path} has a [plugins] table without "
            'claude-mem: add "claude-mem" to its disabled list'
        )
    elif mode == "status":
        print(f"{'[policy drift]':<15}{path} (claude-mem not disabled; --push fixes)")
    elif mode in ("restore", "push"):
        sep = "" if text.endswith("\n\n") or not text else "\n"
        path.write_text(text + sep + GROK_PLUGIN_POLICY)
        print(f"  disabled claude-mem in {path}")


def isolated_claude_mem_settings(base, mem_dir, worker_port, server_port):
    """The default profile's claude-mem settings re-pointed at an org's own
    data dir and ports. These six keys are every place claude-mem would
    otherwise land on the same file or socket as another profile."""
    out = dict(base)
    out.update(
        {
            "CLAUDE_MEM_DATA_DIR": str(mem_dir),
            "CLAUDE_MEM_WORKER_PORT": worker_port,
            "CLAUDE_MEM_QUEUE_REDIS_PREFIX": f"claude_mem_{worker_port}",
            "CLAUDE_MEM_TRANSCRIPTS_CONFIG_PATH": str(
                mem_dir / "transcript-watch.json"
            ),
            "CLAUDE_MEM_SERVER_URL": f"http://127.0.0.1:{server_port}",
            "CLAUDE_MEM_SERVER_BETA_URL": f"http://127.0.0.1:{server_port}",
            **CLAUDE_MEM_TENANT_POLICY,
        }
    )
    return out


def _claude(config_dir, *args, capture=False):
    env = dict(os.environ, CLAUDE_CONFIG_DIR=str(config_dir))
    try:
        return subprocess.run(
            ["claude", *args], env=env, text=True, capture_output=capture
        )
    except FileNotFoundError:  # no claude binary (CI, or restore step 1 skipped)
        return subprocess.CompletedProcess(
            ["claude", *args], 127, "", "claude: not found"
        )


def used_claude_mem_ports(home, exclude=None):
    """(worker ports, server ports) every claude-mem profile under `home`
    claims, except `exclude` -- the registry --new-profile allocates against."""
    used_w, used_s = set(), set()
    for other in home.glob(".claude-mem*/settings.json"):
        if other.parent != exclude:
            w, s = claude_mem_ports(other)
            used_w.add(w)
            used_s.add(s)
    return used_w, used_s


def new_profile(org, dry_run=False, home=HOME):
    """Interactive, idempotent: everything SKILL.md step 7 used to ask a
    human to type, in order, each step skipped when its end state already
    holds. The one step that needs a browser round-trip (the setup-token
    for claude-mem's .env) is shouted, because skipping it is the leak."""
    org = org.lower()
    work = home / "Work"
    matches = (
        [p for p in work.iterdir() if p.is_dir() and p.name.lower() == org]
        if work.is_dir()
        else []
    )
    if not matches:
        raise SystemExit(
            f"no ~/Work/<dir> matching '{org}' -- .zshrc's chpwd hook "
            f"derives the profile from that directory name, so it must "
            f"exist first"
        )
    config_dir = home / f".claude-{org}"
    mem_dir = home / f".claude-mem-{org}"
    env_file = mem_dir / ".env"
    print(f"== config-sync --new-profile {org}{' (dry run)' if dry_run else ''} ==")
    print(
        f"   work dir   {matches[0]}\n   profile    {config_dir}\n   claude-mem {mem_dir}"
    )

    def step(label, done, action):
        if done():
            print(f"  [done]  {label}")
        elif dry_run:
            print(f"  [todo]  {label}")
        else:
            print(f"  [....]  {label}")
            action()
            print(f"  [{'done' if done() else 'FAIL'}]  {label}")

    step("profile directory", config_dir.is_dir, lambda: config_dir.mkdir(mode=0o700))

    def logged_in():
        if not config_dir.is_dir():
            return False
        r = _claude(config_dir, "auth", "status", capture=True)
        return r.returncode == 0 and '"loggedIn": true' in r.stdout

    step(
        "logged in under this profile (browser OAuth, full account)",
        logged_in,
        lambda: _claude(config_dir, "auth", "login"),
    )

    step(
        "shared config linked/merged into the profile (the per-profile part of --push)",
        lambda: (
            (config_dir / "hooks").is_symlink()
            and (config_dir / "settings.json").exists()
            and (config_dir / CLAUDE_BASE_NAME).is_symlink()
        ),
        lambda: sync_profile(config_dir, "push"),
    )

    def plugins_installed():
        r = _claude(config_dir, "plugin", "list", capture=True)
        return (
            r.returncode == 0
            and "claude-mem@thedotmack" in r.stdout
            and "ponytail@ponytail" in r.stdout
        )

    def install_plugins():
        for args in (
            ("marketplace", "add", "thedotmack/claude-mem"),
            ("marketplace", "add", "DietrichGebert/ponytail"),
            ("install", "claude-mem@thedotmack"),
            ("install", "ponytail@ponytail"),
        ):
            _claude(
                config_dir, "plugin", *args
            )  # re-adding a marketplace is a no-op error

    step(
        "claude-mem + ponytail plugins installed in this profile",
        plugins_installed,
        install_plugins,
    )

    settings = mem_dir / "settings.json"
    changed = []  # steps that wrote something the running worker can't see

    def mem_isolated():
        if not settings.exists():
            return False
        d = json.loads(settings.read_text())
        return d.get("CLAUDE_MEM_DATA_DIR") == str(mem_dir) and d.get(
            "CLAUDE_MEM_WORKER_PORT"
        ) not in (None, str(CLAUDE_MEM_DEFAULT_WORKER_PORT))

    def isolate_mem():
        worker, server = allocate_claude_mem_ports(
            *used_claude_mem_ports(home, exclude=mem_dir)
        )
        default = home / ".claude-mem" / "settings.json"
        base = json.loads(default.read_text()) if default.exists() else {}
        mem_dir.mkdir(mode=0o700, exist_ok=True)
        settings.write_text(
            json.dumps(
                isolated_claude_mem_settings(base, mem_dir, worker, server), indent=2
            )
            + "\n"
        )
        changed.append("settings")
        print(f"          worker port {worker}, server port {server}")

    step("claude-mem data dir isolated on its own ports", mem_isolated, isolate_mem)

    # The .zshrc chpwd hook only exports CLAUDE_CONFIG_DIR/CLAUDE_MEM_DATA_DIR
    # for an interactive shell that itself cd's under ~/Work/<Org> -- a
    # headless spawn (a Task/subagent, `claude -p` from a script, cron, CI)
    # inherits its parent's env directly and never runs .zshrc at all, so it
    # silently falls back to the default profile: default worker, default
    # data dir, default keychain billing. Confirmed live 2026-08-31: an
    # adversarial-review subagent launched from a client session landed
    # its observations in the *personal* claude-mem db under a bogus
    # "<version>"-named project (project-name resolution falls back to the
    # plugin's own version string when it can't derive one from cwd either).
    # Claude Code resolves .claude/settings.json from cwd upward regardless
    # of how the process was launched, so a project-level env block at the
    # ~/Work/<Org> root closes the gap the shell hook can't reach -- no
    # shell involved, nothing to bypass.
    org_settings = matches[0] / ".claude" / "settings.local.json"

    def project_env_isolated():
        if not (org_settings.exists() and settings.exists()):
            return False
        try:
            env = json.loads(org_settings.read_text()).get("env", {})
        except (json.JSONDecodeError, OSError):
            return False
        port = json.loads(settings.read_text()).get("CLAUDE_MEM_WORKER_PORT")
        return (
            env.get("CLAUDE_CONFIG_DIR") == str(config_dir)
            and env.get("CLAUDE_MEM_DATA_DIR") == str(mem_dir)
            and env.get("CLAUDE_MEM_WORKER_PORT") == port
        )

    def isolate_project_env():
        port = json.loads(settings.read_text())["CLAUDE_MEM_WORKER_PORT"]
        existing = json.loads(org_settings.read_text()) if org_settings.exists() else {}
        merged = deep_merge(
            existing,
            {
                "env": {
                    "CLAUDE_CONFIG_DIR": str(config_dir),
                    "CLAUDE_MEM_DATA_DIR": str(mem_dir),
                    "CLAUDE_MEM_WORKER_PORT": port,
                }
            },
        )
        org_settings.parent.mkdir(mode=0o700, exist_ok=True)
        org_settings.write_text(json.dumps(merged, indent=2) + "\n")

    step(
        f"{org_settings} env fallback for headless/subagent spawns the shell hook misses",
        project_env_isolated,
        isolate_project_env,
    )

    def has_cred():
        return env_file.exists() and bool(
            CLAUDE_MEM_CRED_RE.search(env_file.read_text())
        )

    def write_cred():
        # Claude Code's shell tool runs commands with stdin on /dev/null, so
        # setup-token's browser flow and the hidden paste below can never
        # complete and the run hangs until its timeout. A piped token (CI)
        # is a different stdin and still passes.
        if os.path.samestat(os.fstat(0), os.stat(os.devnull)):
            print(
                "  [needs terminal] no keyboard input here (stdin is /dev/null). Run this "
                "in a real terminal tab, or copy your token and write the file yourself:\n"
                f"    umask 077; printf 'ANTHROPIC_AUTH_TOKEN=%s\\n' \"$(pbpaste)\" > {env_file}\n"
                "  then re-run --new-profile."
            )
            return
        print("\n  ******************************************************************")
        print(
            "  *  Recommended default (14.x works without it, but this pins billing *"
        )
        print("  *  to this org even if the worker spawns without the config dir). *")
        print(
            "  *  Running                                                           *"
        )
        print(f"  *    CLAUDE_CONFIG_DIR={config_dir} claude setup-token")
        print("  *  now -- finish the browser flow, copy the token it prints, paste  *")
        print("  *  it below (input hidden). Ctrl-C skips it; the profile then bills *")
        print("  *  through its own Keychain login.                                  *")
        print("  ******************************************************************\n")
        _claude(config_dir, "setup-token")
        token = getpass.getpass("  paste the token: ").strip()
        if not token:
            print(
                "  no token given -- skipped. 14.x falls back to this profile's own "
                "login; re-run --new-profile to add the .env pin later"
            )
            return
        mem_dir.mkdir(mode=0o700, exist_ok=True)
        env_file.write_text(
            "# Read by claude-mem before every SDK spawn. A credential here makes it\n"
            "# skip its Keychain lookup, so billing stays on this org even if the\n"
            "# worker spawns without this profile's config dir (SKILL.md step 7).\n"
            "# Written by sync.py --new-profile; regenerate with `claude setup-token`\n"
            "# when the pid-guard hook reports AUTH FAILING (tokens last ~a year).\n"
            f"ANTHROPIC_AUTH_TOKEN={token}\n"
        )
        env_file.chmod(0o600)
        changed.append(".env")

    step(
        "claude-mem .env credential (recommended: pins billing to this org)",
        has_cred,
        write_cred,
    )

    def worker_pids():
        if not settings.exists():
            return []
        port = json.loads(settings.read_text()).get("CLAUDE_MEM_WORKER_PORT")
        r = subprocess.run(
            ["lsof", f"-tiTCP:{port}", "-sTCP:LISTEN"], capture_output=True, text=True
        )
        return [int(p) for p in r.stdout.split()]

    # A worker that booted before settings/.env changed keeps the old values
    # until it dies; a worker that booted after them is fine where it is.
    step(
        "running worker has seen the current settings and credential",
        lambda: not changed or not worker_pids(),
        lambda: [os.kill(p, 15) for p in worker_pids()],
    )

    print(
        "\n  next: open a NEW shell, cd into the work dir, start Claude Code once, then"
    )
    print(
        "        curl -s localhost:$(python3 -c 'import json;print(json.load(open(\""
        + str(settings)
        + '"))["CLAUDE_MEM_WORKER_PORT"])\')/api/health'
    )
    print(
        "        authMethod must be 'Gateway auth token' (with .env) or end in"
        f" 'profile={config_dir.name}', never 'profile=default'."
    )
    print(
        "        Optional MCP (linear/lucid/tally) is per profile too -- see SKILL.md step 9.\n"
    )
    check_claude_mem_isolation(home)


MODEL_OVERRIDE_RE = re.compile(
    r"CLAUDE_CODE_(SUBAGENT_MODEL(_FORCE)?|EFFORT_LEVEL)"
    r"|^\s*(alias|function)\b.*\bclaude\b.*--(model|effort)\b",
    re.MULTILINE,
)


def check_model_overrides(home=HOME):
    """Flag anything on the live machine that would override or silently
    replace an agent charter's own model and effort: the env vars in any profile's settings
    or shell rc, or a claude alias that pins --model/--effort. CI only sees
    tracked files, so an untracked profile settings file is caught here."""
    candidates = [d / "settings.json" for d in home.glob(".claude*") if d.is_dir()]
    candidates += [
        home / n for n in (".zprofile", ".zshrc", ".zshenv", ".zprofile.local")
    ]
    hits = []
    for path in candidates:
        try:
            text = path.read_text()
        except OSError:
            continue
        for m in MODEL_OVERRIDE_RE.finditer(text):
            hits.append(f"{path}: {m.group(0).strip()[:60]}")
    if hits:
        for h in hits:
            print(f"[LEAK RISK]    model/effort override -- {h}")
    else:
        print("[isolated]     no model/effort override in any profile or shell rc")


MODEL_ID_RE = re.compile(rb"claude-(fable|opus|sonnet|haiku)-(\d+)-(\d{1,2})(?![\d-])")


def latest_model_ids(blob):
    """Newest canonical model ID per family found in a claude binary.

    Date-suffixed IDs (claude-opus-4-20250514) are skipped by the 2-digit
    minor cap, so only real version numbers compete.
    """
    best = {}
    for fam, major, minor in MODEL_ID_RE.findall(blob):
        ver = (int(major), int(minor))
        if ver > best.get(fam, (0, 0)):
            best[fam] = ver
    return {f"claude-{f.decode()}-{v[0]}-{v[1]}" for f, v in best.items()}


def check_model_effort_coverage(home=HOME):
    """Warn when a live profile's modelSettings lacks an entry for the newest
    model of any family the installed claude knows. modelSettings matches exact
    IDs only, so a new version silently falls back to the global effort."""
    exe = shutil.which("claude")
    if not exe:
        print("[skip]         model effort coverage (claude not on PATH)")
        return
    # shortcut: whole-file read, ~200MB; switch to mmap if the binary outgrows RAM.
    latest = latest_model_ids(Path(exe).resolve().read_bytes())
    bad = False
    for d in sorted(home.glob(".claude*")):
        path = d / "settings.json"
        try:
            have = set(json.loads(path.read_text()).get("modelSettings") or {})
        except (OSError, ValueError):
            continue
        if not have:  # not a Claude profile (claude-mem dirs and the like)
            continue
        if missing := sorted(latest - have):
            bad = True
            print(f"[effort gap]   {path}: no modelSettings for {', '.join(missing)}")
    if not bad:
        print("[effort ok]    every newest model has a modelSettings entry")


def check_exposed_skills():
    """Warn on exposed-skill links whose ai-tools target is missing (ai-tools not
    cloned as a sibling of this repo)."""
    skills = repo_path(".claude/user/skills")
    for link in sorted(skills.iterdir()) if skills.is_dir() else []:
        if link.is_symlink() and not link.exists():
            print(f"[dangling]     {link.name} (clone ai-tools next to this repo)")


def drop_legacy_skills_link(skills_link, mode):
    """Org profiles used to link the whole configs skills dir; remove that link
    (never real data) so they start empty."""
    if not skills_link.is_symlink():
        return
    # Only our own link is ours to remove; a foreign link is user data.
    own = repo_path(".claude").resolve()
    if not skills_link.resolve().is_relative_to(own):
        return
    if mode == "status":
        print(f"[legacy link]  {skills_link} (--restore/--push removes it)")
    elif mode in ("restore", "push"):
        skills_link.unlink()
        print(f"  removed legacy skills link {skills_link}")


def _tilde(path):
    try:
        return f"~/{path.relative_to(HOME)}"
    except ValueError:
        return str(path)


def claude_mem_dir(profile_dir):
    """~/.claude -> ~/.claude-mem, ~/.claude-<org> -> ~/.claude-mem-<org>."""
    suffix = profile_dir.name.removeprefix(".claude")
    return profile_dir.parent / f".claude-mem{suffix}"


def _is_rules_import(line):
    """A claude-mem rules import line, whichever tenant it points at."""
    line = line.strip()
    return line.startswith("@~/.claude-mem") and line.endswith("/MY-RULES.md")


def sync_claude_md(profile_dir, mode):
    """Per-tenant CLAUDE.md: a real file that imports the shared base (and the
    tenant's own claude-mem rules when they exist). Never overwritten once it
    is a real file that already imports the base, so what claude-mem appends
    survives; only a missing base import is repaired."""
    dst = profile_dir / "CLAUDE.md"
    base_import = f"@{_tilde(profile_dir / CLAUDE_BASE_NAME)}"
    rules = claude_mem_dir(profile_dir) / "MY-RULES.md"
    stub = base_import + "\n"
    if rules.exists():
        stub += f"@{_tilde(rules)}\n"
    real = dst.is_file() and not dst.is_symlink()
    has_base = real and base_import in dst.read_text()
    if mode == "status":
        foreign = [
            ln.strip()
            for ln in (dst.read_text().splitlines() if real else [])
            if _is_rules_import(ln) and ln.strip() != f"@{_tilde(rules)}"
        ]
        if foreign:
            print(f"[foreign rules] {dst} ({foreign[0]} belongs to another tenant)")
        elif has_base:
            print(f"[tenant file]  {dst}")
        elif dst.is_symlink():
            print(f"[shared link]  {dst} (leaks across tenants, --push replaces it)")
        elif real:
            print(f"[no base]      {dst} (missing {base_import}, --push repairs it)")
        else:
            print(f"[missing]      {dst} (--push writes it)")
        return
    if mode == "pull" or has_base:
        return  # generated per machine, never lives in the repo
    if real:
        old = dst.read_text()
        backup_if_real_file(dst)
        if f"@{_tilde(rules)}" in old.splitlines():
            stub = base_import + "\n"  # already imported below, don't repeat it
        stub += old if old.startswith("\n") else "\n" + old
    elif dst.is_symlink():
        dst.unlink()
    ensure_parent(dst)
    dst.write_text(stub)
    print(f"  wrote {dst}")


def sync_profile(profile_dir, mode):
    """The per-Claude-profile slice of a sync: shared symlinks plus the
    settings merge, for one ~/.claude[-<org>] directory."""
    print(f"-- profile {profile_dir} --")
    for src, rel in CLAUDE_PROFILE_SYMLINKS:
        sync_symlink(src, profile_dir / rel, mode)
    sync_claude_md(profile_dir, mode)
    sync_claude_mem_policy(profile_dir, mode)
    if profile_dir == HOME / ".claude":
        for src, rel in CLAUDE_DEFAULT_ONLY_SYMLINKS:
            sync_symlink(src, profile_dir / rel, mode)
        if mode == "status":
            check_exposed_skills()
            base = repo_path(".claude/user/CLAUDE.md")
            if any(_is_rules_import(ln) for ln in base.read_text().splitlines()):
                print(
                    f"[leaked rules] {base} (remove the MY-RULES import, it is shared)"
                )
    else:
        drop_legacy_skills_link(profile_dir / "skills", mode)
    for src, rel in CLAUDE_PROFILE_MERGES:
        sync_merge(src, profile_dir / rel, mode)


def run(mode):
    print(f"== config-sync --{mode} ==")
    for src, dst in SYMLINKS:
        sync_symlink(src, dst, mode)
    for profile_dir in claude_profile_dirs():
        sync_profile(profile_dir, mode)
    for src, dst in COPIES:
        sync_copy(src, dst, mode)
    sync_iterm2(mode)
    sync_iterm2_workgroups(mode)
    sync_iterm2_app_prefs(mode)
    sync_grok_plugin_policy(mode)
    for src, dst, drop_keys in TRIMMED_COPIES:
        sync_trimmed(src, dst, drop_keys, mode)
    if mode == "status":
        check_claude_mem_isolation()
        check_model_overrides()
        check_model_effort_coverage()


def main():
    args = sys.argv[1:]
    if "--selftest" in args:
        _selftest()
        return
    if "--new-profile" in args:
        i = args.index("--new-profile")
        if i + 1 >= len(args) or args[i + 1].startswith("--"):
            raise SystemExit("usage: sync.py --new-profile <org> [--dry-run]")
        new_profile(args[i + 1], dry_run="--dry-run" in args)
        return
    mode = "status"
    for flag, name in (
        ("--restore", "restore"),
        ("--push", "push"),
        ("--pull", "pull"),
    ):
        if flag in args:
            mode = name
    run(mode)


if __name__ == "__main__":
    main()

#!/bin/sh
# Links skills/<name>/ into AGENTS_HOME/skills and CLAUDE_HOME/skills.
# Removes stale symlinks pointing into this repo and skips non-symlink targets.
set -eu

repo=$(cd "$(dirname "$0")/../.." && pwd)
agents=${AGENTS_HOME:-$HOME/.agents}
claude=${CLAUDE_HOME:-$HOME/.claude}

mkdir -p "$agents/skills" "$claude/skills"

ours() {
    [ -L "$1" ] || return 1
    case $(readlink "$1") in
        "$repo"/*) return 0 ;;
        *) return 1 ;;
    esac
}

link_skill() {
    src=$1
    dst=$2
    if [ -L "$dst" ] || [ ! -e "$dst" ]; then
        ln -sfn "$src" "$dst"
        echo "linked $dst -> $src"
    else
        echo "skipped $dst: exists and is not a symlink" >&2
    fi
}

for target_dir in "$agents/skills" "$claude/skills"; do
    for entry in "$target_dir"/*; do
        [ -L "$entry" ] || continue
        if ours "$entry" && [ ! -e "$entry" ]; then
            rm "$entry"
            echo "removed stale link $entry"
        fi
    done
done

for d in "$repo"/skills/*/; do
    [ -f "${d}SKILL.md" ] || continue
    name=$(basename "$d")
    src=${d%/}
    link_skill "$src" "$agents/skills/$name"
    link_skill "$src" "$claude/skills/$name"
done

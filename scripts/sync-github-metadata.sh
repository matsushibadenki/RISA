#!/bin/sh
set -eu

repo=matsushibadenki/RISA
description='Python research prototype for learning reusable relational world models from structured events. Reproducible benchmarks test prediction, compositional planning, and transfer to unseen situations.'
topics='python,artificial-intelligence,world-model,relational-learning,symbolic-ai,continual-learning,automated-planning,compositional-generalization,reproducible-research'

case "${1-}" in
    --dry-run)
        printf '%s\n' "$repo" "$description" "$topics"
        ;;
    '')
        gh repo edit "$repo" --description "$description" --add-topic "$topics"
        gh repo view "$repo" --json description,repositoryTopics
        ;;
    *)
        printf '%s\n' "Usage: $0 [--dry-run]" >&2
        exit 2
        ;;
esac

#!/bin/sh
# Standalone local application controller. The caller owns its locks, inventory,
# playbook and service lifecycle. No Ansibler package is required at runtime.
set -eu
root=$(CDPATH= cd -P "$(dirname -- "$0")/.." && pwd -P)
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
. "$root/bootstrap/controller.sh"
prepare_ansible_controller "$root" "$root/wheelhouse" "$work"
printf 'Ansible controller source=%s core=%s\n' "$controller_source" "$controller_version" >&2
if [ "$controller_source" = installed ]; then
    # Native execution retains the caller's signal and exit-code behavior.
    rm -rf -- "$work"
    trap - EXIT INT TERM
    exec "$controller" -I -B -m ansible.cli.playbook "$@"
fi
"$controller" -I -B -m ansible.cli.playbook "$@"

# Ansibler controller integration

The exact source revision is recorded in `bootstrap/ANSIBLER.REVISION`.
CI verifies the shared controller files against that revision and checks the
committed playbooks using Ansibler in an isolated development environment.
The supported Raspberry Pi controller is installed-native core 2.14.18 on
Python 3.11; the development linter remains on its independently pinned
Python/core environment. Native reuse does not require the Ansibler package
on the appliance or new system packages. No offline product bundle is claimed
by this change. No automatic deployment is added.

This first increment qualifies the existing privileged publication playbook and all other playbooks in CI. Publication keeps the prior sudo -n ansible-playbook command and its existing authorization boundary; the playbook reports the controller version actually used. Do not substitute a user-owned wrapper beneath sudo. The local wrapper is used only for syntax validation, not root execution. The owner-side release build, activation, recovery and existing publication tests remain unchanged.

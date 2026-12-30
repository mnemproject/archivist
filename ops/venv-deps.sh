# What a suite's venv needs beyond its own `.[test]`. SOURCED by ops/setup.sh and ops/rebuild-venvs.sh, never run:
# when each kept its own list, setup.sh's fell behind and the `tests` suite stopped at collection, running nothing
# (2026-12-24).
# Sibling services a suite imports without declaring them. They are not runtime deps, so they stay out of each
# pyproject; each brings its own third-party deps.
#   arann      founds the archive and drives the real clients (its intake, with extras, is added by the callers)
#   index      its joiner and upload tests drive the real ingest edge and a full bootstrap Stack
#   custodian-toolbox, autoapprover   pytest cannot collect the org-plan and blueprint tests without them
#   custodian-toolbox   also intake and autoapprover: its end-to-end invite and join tests drive the real ones, and
#              without them are skipped, not failed
#   content    tests/test_pq_v2_writers.py imports custodian_toolbox
#   concierge  tests/test_mail_archive.py imports mnembyte
#   tests      test_keyring_escrow.py and the restore in test_zz_poc_status_rollback.py import custodian_toolbox
siblings_for() {
  case "$1" in
    content|tests) echo "custodian-toolbox";;
    concierge) echo "mnembyte";;
    arann) echo "content mnembook physical principal-registry bootstrap index autoapprover custodian-toolbox";;
    custodian-toolbox) echo "content mnembook physical principal-registry bootstrap index intake autoapprover";;
    autoapprover) echo "content mnembook physical principal-registry bootstrap index";;
    index) echo "content mnembook physical principal-registry bootstrap";;
  esac
}
# Extra test deps on top of `.[test]`, kept out of the extras on purpose.
#   bootstrap, mnembook, tests: what the CI workflows install (substrate-interface WITH the hyphen; the
#     unhyphenated `substrateinterface` is a different package that lacks Keypair). tests/ also needs fastapi
#     and httpx2 (starlette.testclient): several of its files import them at the top, and one that cannot be
#     imported stops the whole suite at collection.
#   custodian-toolbox: httpx, for the TestClient of the same end-to-end tests.
#   content: mnem_core.pqbind (tests/test_pqbind.py, tests/test_custodian_mode.py) imports substrateinterface.
extra_deps_for() {
  case "$1" in
    bootstrap|mnembook|content) echo "substrate-interface>=1.7";;
    tests) echo "substrate-interface>=1.7 fastapi httpx2";;
    custodian-toolbox) echo "httpx>=0.27";;
  esac
}

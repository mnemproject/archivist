"""pub.feed: `<base>/<product>/<channel>/latest.json` answers, names this version and verifies.

Verified under the key in MNEM_PUB_PINNED_KEY_<CHANNEL> (the updater's pinned key for the line), never under the key the record names.
Also fails on an expired feed (`expires_at` in the past). Read-only. Evidence: version, artifact count, the
publisher's short key id, expiry; never the signature."""
from release_checks import pub_common as pc
from release_checks.core import ok


@pc.guarded
def run(cfg, ctx):
    rec = pc.load_feed(cfg)  # signature, pinned key, expiry (timezone-aware), min_host_version, names, no repeats
    return ok("feed names %s %s %s, %d artifacts, signed by pinned key %s..., expires %s" % (
        rec["product"], rec["channel"], rec["version"], len(rec.get("artifacts") or []), rec["publisher"][:8],
        rec["expires_at"]))

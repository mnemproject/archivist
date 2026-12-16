"""pub.update: an install of the previous version offers and applies this one.

Needs from the release step (all env): MNEM_PUB_PREV_VERSION; MNEM_PUB_PREV_URL (https; the previous artifact's
OWN URL: it is dated by its own released_at, so it is not derivable from the new feed); MNEM_PUB_PREV_SHA256 (its
sha256, which the feed does not carry: the zip is verified against it BEFORE it is extracted, and without it the
check is `error`); MNEM_PUB_UPDATE_CMD (a JSON list). It installs the previous artifact, runs the command in the
install folder, and then requires BOTH the command's report (one JSON line `{"offered": V, "applied": V}` for the new
version; a decision for the room's owner, see the PR) AND the install to be exactly the NEW SIGNED payload: its
FILES.json must hash to the feed's `files_sha256` and every file must match it (`pub_common.verify_install`, the
updater's own `verify_payload` rule). A version file or a report the command wrote itself proves nothing here.
The command is given MNEM_PUB_FEED_URL and runs behind the wall WITH outbound HTTPS (port 443) only. THIS RUNS
DOWNLOADED CODE: see pub_common.wall_profile. Nothing the install holds is ever put in the evidence."""
import json
import os
import re

from release_checks import pub_common as pc
from release_checks.core import ok


@pc.guarded
def run(cfg, ctx):
    cmd = pc.command_from_env(cfg, "MNEM_PUB_UPDATE_CMD")
    prev = cfg.env.get("MNEM_PUB_PREV_VERSION")
    if not prev:
        raise pc.PubError("MNEM_PUB_PREV_VERSION is not set")
    prev_sha = cfg.env.get("MNEM_PUB_PREV_SHA256", "")
    if not re.fullmatch(r"[0-9a-f]{64}", prev_sha):
        raise pc.PubError("MNEM_PUB_PREV_SHA256 is not set (64 lower-case hex): the previous build cannot be verified")
    prev_url = cfg.env.get("MNEM_PUB_PREV_URL", "")
    if not (prev_url.startswith("https://") or (cfg.allow_http and prev_url.startswith("http://"))):
        raise pc.PubError("MNEM_PUB_PREV_URL must be the previous artifact's https:// URL")
    if prev == cfg.version:
        raise pc.PubError("the previous version is the published version; nothing to update from")
    rec = pc.load_feed(cfg)
    art = pc.payload_artifact(rec)
    zpath = os.path.join(ctx.scratch, "previous.zip")
    pc.download(prev_url, zpath)
    if pc.sha256_file(zpath) != prev_sha:
        raise pc.FeedProblem("the previous artifact's sha256 is not the one the release step gave")
    folder = os.path.join(ctx.scratch, "previous")
    os.makedirs(folder)
    try:
        pc.safe_extract(zpath, folder)
    except pc.FeedProblem:
        raise
    except Exception as e:
        raise pc.FeedProblem("the previous artifact is not a readable zip (%s)" % type(e).__name__)
    env = pc.clean_env(ctx.scratch)
    env["MNEM_PUB_FEED_URL"] = cfg.feed_url
    rc, out = pc.run_command(cmd, folder, env, scratch=ctx.scratch, network=True, runtime=pc.runtime_paths(cfg))
    if rc != 0:
        raise pc.FeedProblem("the update command exited %d" % rc)
    try:
        report = json.loads(out.strip().splitlines()[-1])
    except (ValueError, IndexError):
        raise pc.FeedProblem("the update command did not print a JSON report")
    if not isinstance(report, dict) or report.get("offered") != cfg.version or report.get("applied") != cfg.version:
        raise pc.FeedProblem("the update from %s did not offer and apply %s" % (prev, cfg.version))
    why = pc.verify_install(folder, art)
    if why:
        raise pc.FeedProblem("the command reported the update but %s" % why)
    return ok("an install of %s offered and applied %s; its files are exactly the signed payload's (files_sha256 %s...)"
              % (prev, cfg.version, art["files_sha256"][:12]))

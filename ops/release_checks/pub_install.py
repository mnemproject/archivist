"""pub.install: the download installs in a clean folder and `doctor` is green.

Downloads the payload artifact, checks its sha256, extracts it with
member-name and symlink refusal into a fresh folder, and runs MNEM_PUB_DOCTOR_CMD (a JSON list, run from the
extracted folder, exit 0 is green). THIS RUNS DOWNLOADED CODE, so `pub_common.run_command` puts it behind a sandbox-exec wall (reads of the
real home denied, writes only under the scratch dir, NO network of any kind, no keychain) and kills its whole process group when it exits
or times out; with no wall available the check is `error`. The command gets a scratch HOME and a minimal env."""
import os

from release_checks import pub_common as pc
from release_checks.core import ok


@pc.guarded
def run(cfg, ctx):
    doctor = pc.command_from_env(cfg, "MNEM_PUB_DOCTOR_CMD")
    rec = pc.load_feed(cfg)
    art = pc.payload_artifact(rec)  # the payload zip, as the updater installs it
    zpath = os.path.join(ctx.scratch, "install.zip")
    pc.download(pc.artifact_url(cfg, rec, art["name"]), zpath)
    if pc.sha256_file(zpath) != art.get("sha256"):
        raise pc.FeedProblem("%s: sha256 differs from the feed" % art.get("name"))
    folder = os.path.join(ctx.scratch, "clean")
    os.makedirs(folder)
    try:
        members = pc.safe_extract(zpath, folder)
    except Exception as e:
        if isinstance(e, pc.FeedProblem):
            raise
        raise pc.FeedProblem("the artifact is not a readable zip (%s)" % type(e).__name__)
    rc, _ = pc.run_command(doctor, folder, pc.clean_env(ctx.scratch), scratch=ctx.scratch,
                            runtime=pc.runtime_paths(cfg))
    if rc != 0:
        raise pc.FeedProblem("doctor exited %d after installing %s (%d members)" % (rc, art["name"], members))
    return ok("%s extracted (%d members) into a clean folder; doctor exited 0" % (art["name"], members))

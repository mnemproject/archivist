"""pub.download: each artifact in the verified feed downloads from the signed link; its sha256 and size match.

The download URL is derived as the updater does (pub_common.artifact_url: `<line>/<YYYY-MM>/<DD>/<name>` beside the feed, dated by the signed released_at). Read-only.
MNEM_PUB_MAX_BYTES caps one download (default 500 MB). Evidence: artifact names, sizes, short hashes."""
import os

from release_checks import pub_common as pc
from release_checks.core import ok


@pc.guarded
def run(cfg, ctx):
    rec = pc.load_feed(cfg)
    limit = int(cfg.env.get("MNEM_PUB_MAX_BYTES", pc.MAX_DOWNLOAD))
    done = []
    for i, art in enumerate(rec.get("artifacts") or []):
        if not (isinstance(art.get("name"), str) and isinstance(art.get("sha256"), str)
                and type(art.get("size")) is int and art["size"] > 0):
            raise pc.FeedProblem("artifact %d lacks name, sha256 or size" % i)
        dest = os.path.join(ctx.scratch, "artifact-%d" % i)
        got = pc.download(pc.artifact_url(cfg, rec, art["name"]), dest, limit)
        if got != art["size"]:
            raise pc.FeedProblem("%s: downloaded %d bytes, the feed says %d" % (art["name"], got, art["size"]))
        if pc.sha256_file(dest) != art["sha256"]:
            raise pc.FeedProblem("%s: sha256 differs from the feed" % art["name"])
        done.append("%s %d bytes sha256 %s..." % (art["name"], got, art["sha256"][:12]))
    if not done:
        raise pc.FeedProblem("the feed lists no artifacts")
    return ok("%d artifacts match the feed: %s" % (len(done), "; ".join(done)))

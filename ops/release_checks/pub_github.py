"""pub.github: the public repo's tag, release and asset match the feed. Read-only, unauthenticated GitHub API.

Repo from MNEM_PUB_GITHUB_REPO (owner/name; required). Tag from MNEM_PUB_GITHUB_TAG, default `v<version>`.
Fails when: the release for the tag is missing or a draft; the release's tag_name differs; an artifact of the
feed has no asset of the same name and size; the asset's content hash differs from the feed's sha256 (GitHub's
`digest` field when it reports one, else the asset is downloaded from its `browser_download_url` and hashed; no
digest and no URL is a failure, never a pass); or the tag does not point at the feed's `source_revision` (when the
feed has one). The `prerelease` flag is NOT checked (the plan does not say which a nightly should be). The commit a tag names is read from the refs API (an annotated tag is
dereferenced once)."""
import hashlib
import json
import re

from release_checks import pub_common as pc
from release_checks.core import ok

API = "https://api.github.com"


def _get(path):
    status, _, body = pc.fetch(API + path)
    if status == 404:
        return None
    if status != 200:
        raise pc.PubError("GitHub answered HTTP %d for %s" % (status, path.split("?")[0]))
    try:
        return json.loads(body.decode("utf-8"))
    except ValueError:
        raise pc.PubError("GitHub's answer for %s is not JSON" % path.split("?")[0])


@pc.guarded
def run(cfg, ctx):
    repo = cfg.env.get("MNEM_PUB_GITHUB_REPO", "")
    if not re.fullmatch(r"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+", repo):
        raise pc.PubError("MNEM_PUB_GITHUB_REPO must be owner/name")
    tag = cfg.env.get("MNEM_PUB_GITHUB_TAG") or "v" + cfg.version
    if not re.fullmatch(r"[A-Za-z0-9._/-]+", tag):
        raise pc.PubError("the tag name is not plain")
    rec = pc.load_feed(cfg)
    rel = _get("/repos/%s/releases/tags/%s" % (repo, tag))
    if rel is None:
        raise pc.FeedProblem("no GitHub release for tag %s" % tag)
    if rel.get("draft"):
        raise pc.FeedProblem("the GitHub release for %s is still a draft" % tag)
    if rel.get("tag_name") != tag:
        raise pc.FeedProblem("the release's tag_name is not %s" % tag)
    assets = {a.get("name"): a for a in rel.get("assets") or []}
    if not rec.get("artifacts"):
        raise pc.FeedProblem("the feed lists no artifacts to compare the release with")
    for art in rec.get("artifacts") or []:
        a = assets.get(art.get("name"))
        if a is None:
            raise pc.FeedProblem("the release has no asset named %s" % art.get("name"))
        if a.get("size") != art.get("size"):
            raise pc.FeedProblem("asset %s is %s bytes, the feed says %s" % (art["name"], a.get("size"),
                                                                              art.get("size")))
        digest = a.get("digest")
        if isinstance(digest, str) and digest.startswith("sha256:"):
            got = digest[7:]
        else:
            url = a.get("browser_download_url")
            if not (isinstance(url, str) and (url.startswith("https://") or (cfg.allow_http and url.startswith("http://")))):
                raise pc.FeedProblem("asset %s has no digest and no https download URL to hash" % art["name"])
            status, _, body = pc.fetch(url, max_bytes=int(cfg.env.get("MNEM_PUB_MAX_BYTES", pc.MAX_DOWNLOAD)))
            if status != 200:
                raise pc.FeedProblem("asset %s download answered HTTP %d" % (art["name"], status))
            got = hashlib.sha256(body).hexdigest()
        if got != art.get("sha256"):
            raise pc.FeedProblem("asset %s has a different sha256 than the feed" % art["name"])
    want = rec.get("source_revision")
    if isinstance(want, str) and want:
        ref = _get("/repos/%s/git/ref/tags/%s" % (repo, tag))
        if ref is None:
            raise pc.FeedProblem("the tag %s does not exist in the repo" % tag)
        obj = ref.get("object") or {}
        sha = obj.get("sha")
        if obj.get("type") == "tag":
            t = _get("/repos/%s/git/tags/%s" % (repo, sha))
            sha = ((t or {}).get("object") or {}).get("sha")
        if sha != want:
            raise pc.FeedProblem("the tag %s points at a different commit than the feed's source_revision" % tag)
    return ok("release %s (%d assets) matches the feed: names, sizes%s%s" % (
        tag, len(assets), ", sha256 where GitHub reports it", ", tag commit" if want else ""))

# The on-node index push-watcher

The node-side detector that keeps the chain-free App Engine index warm: each cycle it projects the ACL
membership snapshot and POSTs a `/projection-event` for every book **on a served channel** whose on-chain
`custodian_metadata` root changed. Source of record for all three deployment artifacts lives here:

| file | installs to | what it is |
|---|---|---|
| `push-watcher.py` | `/opt/mnem/push_watcher.py` | the watcher itself (bind-mounted into the container) |
| `run-push-watcher.sh` | `/opt/mnem/run-push-watcher.sh` | launcher — `docker run --name mnem-index-push …` |
| `mnem-index-push.service` | `/etc/systemd/system/` | the systemd unit |

The runtime signing key is fetched from Secret Manager (`session-runtime-key`) at boot; it is never in
these files. The other values (index URL, custodian ss58, secret name) are non-secret config in the
launcher — edit them for a different tenant.

## Served-channel scope

The watcher POSTs a projection-event for a channel when the deployment's custodian (`MNEM_CUSTODIAN_SS58`,
the custodian the console shows) is its data **custodian** OR an **actant** on it. The custodian field is what
serves a book the custodian provisioned for a person: it seats only the person as actant, so an actant-only
rule never served it and the index never learned the book (mnembyte ch48, 2026-12-12). The scope identity is
`MNEM_CUSTODIAN_SS58`, NOT the push signer (a narrow runtime key). Pinned in `../tests/test_push_watcher.py`.

The cost: the field is the same on every channel of a deployment, so a book the custodian only governs is
served too. The index acks such an adopt (`unserved`, no retry), so it is one no-op per root change. The
unfiltered watcher once retry-stormed for three days on such a book (incident 2026-08-31) before that ack
existed. `last_roots` is in memory, so a watcher restart re-sends one event per served channel.

## One watcher, always — the `--name` discipline

`docker run` in the foreground is a child of dockerd, not of the systemd service cgroup. So
`systemctl restart` kills the docker CLIENT while the container keeps running under dockerd, and the next
`ExecStart` launches ANOTHER. Without a fixed `--name` this leaks a container on every restart — three ran
concurrently for six weeks (incident 2026-09-03), duplicating projection-events and flapping the ACL
heartbeat (200/403) as they raced the cursor. The unit fixes it: a fixed `--name`, `ExecStartPre=docker
rm -f` to clear any leftover before start, and `ExecStop=docker stop` for a clean stop.

## Install / update

    # 1. code + provisioning onto the node
    sudo cp push-watcher.py            /opt/mnem/push_watcher.py
    sudo cp run-push-watcher.sh        /opt/mnem/run-push-watcher.sh
    sudo chmod +x                      /opt/mnem/run-push-watcher.sh
    sudo cp mnem-index-push.service    /etc/systemd/system/mnem-index-push.service
    sudo systemctl daemon-reload

    # 2. one-time: remove any pre-existing UNNAMED/leaked watcher containers (from before --name)
    sudo docker ps --filter ancestor=$(grep -oP '(?<=IMAGE=")[^"]+' /opt/mnem/run-push-watcher.sh) \
      --format '{{.Names}}' | grep -v '^mnem-index-push$' | xargs -r sudo docker rm -f

    # 3. (re)start — ExecStartPre/ExecStop keep it to exactly one named container henceforth
    sudo systemctl restart mnem-index-push
    sudo systemctl enable  mnem-index-push

## Verify

    sudo docker ps --format '{{.Names}}'                 # exactly one: mnem-index-push
    sudo journalctl -u mnem-index-push -f | grep 'cycle ok'
    # cycle ok: … events_pushed=<n>/<total> served_channels=<count>

`served_channels` should equal the number of channels the custodian authors (not the total book count),
and no `b0273ce6`/governed-only book should appear in the POSTs.

## Lifecycle one-shots (chain pauser)

`push-watcher.py --pause` / `--resume` mark the ACL paused/resumed for the chain snapshot tooling; they are
NOT wired to SIGTERM, so a plain restart never falsely pauses the gate.

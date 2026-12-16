"""Shared fixtures for the agent-message tests (organization plan D3): chain addresses, a stand-in signature
scheme (sha256 over the signer's address and the bytes — the post office only ever calls `verify`), and a
builder for a signed `POST /send` body that seals with the REAL `content.mail.seal_mail`."""
import hashlib
from datetime import datetime, timezone

from content.keywrap import generate_recipient_keypair

from postoffice.agent import build_send

# real ss58 shapes (the Substrate dev keys), so the checksum passes wherever scalecodec is installed
AGENT = "5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY"        # the sending agent
STRANGER = "5FLSigC9HGRKVhB9FiEo4Y3koPsNmBmLJbpXg2mp1hXcS59Y"     # an agent nobody listed
PERSON = "5FHneW46xGXgs5mUiveU4sbTyGBzmstUspZC92UhjJM694ty"       # the recipient
POSTOFFICE = "5DAAnrj7VHTznn2AWBemMuyBwZWs6FNFjdyVXUeYum3PTXFy"   # the post office's own key
DEPLOYMENT = "acme"
NOW = datetime(2026, 12, 7, 10, 0, 0, tzinfo=timezone.utc)
SENT_AT = "2026-12-07T10:00:00Z"


SECRET = b"s" * 32                                               # the per-deployment sender-reference secret


def ss58_encode(public_key: bytes, prefix: int) -> str:
    """Pure-Python ss58 (one-byte prefixes) — to spell ONE key under several prefixes (gate B1)."""
    body = bytes([prefix]) + public_key
    raw = body + hashlib.blake2b(b"SS58PRE" + body, digest_size=64).digest()[:2]
    alphabet = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
    n, out = int.from_bytes(raw, "big"), ""
    while n:
        n, r = divmod(n, 58)
        out = alphabet[r] + out
    return "1" * (len(raw) - len(raw.lstrip(b"\0"))) + out


def public_key(address: str) -> bytes:
    from content.directory_machine import _ss58_parts
    return _ss58_parts(address)[1]


def aliases(address: str) -> dict:
    """{prefix: spelling} of one key."""
    pub = public_key(address)
    return {p: ss58_encode(pub, p) for p in (42, 43, 0, 2)}


def sign_as(address):
    def sign(data: bytes) -> str:
        return hashlib.sha256(address.encode() + b"|" + data).hexdigest()
    return sign


def fake_verify(address, data, signature):
    """Like sr25519: the signature belongs to the KEY, so it verifies under every ss58 spelling of that key."""
    from content.directory_machine import address_key
    canonical = ss58_encode(bytes.fromhex(address_key(address)), 42) if not address_key(address).startswith("raw:") \
        else address
    return signature == sign_as(canonical)(data)


def recipient_keys():
    return generate_recipient_keypair()


def signed_send(*, sender=AGENT, recipient=PERSON, enc_pub=None, body=b"hello from an agent", subject="hi",
                nonce="a" * 32, sent_at=SENT_AT, deployment=DEPLOYMENT, signer=None):
    if enc_pub is None:
        enc_pub = recipient_keys()[1]
    return build_send(deployment=deployment, sender=sender, recipient=recipient, recipient_enc_key=enc_pub,
                      body=body, sign=signer or sign_as(sender), sent_at=sent_at, nonce=nonce, subject=subject)

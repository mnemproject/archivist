//! R3 — cross-operator request verification (the signed-request path; the analog of `capability` for
//! cross-OPERATOR auth, where a shared HMAC key can't exist).
//!
//! A remote requester signs each fetch/push with a generic ed25519 **device key**; a one-time
//! **delegation** (the on-chain identity vouched for that device key) binds it to an `address`. This host
//! verifies the device signature over the request, verifies the delegation, checks freshness, and then
//! checks the **on-chain ACL** (injected `is_member` — listener for reads, actant for pushes). The chain is
//! the shared trust anchor; no shared secret. The precious chain key never signs a request — it only signs
//! the delegation once.
//!
//! The canonical messages are byte-identical to the Python `content.reqauth`, proven by a Python-minted
//! golden (mirrors the `capability` MS-2 contract). The delegation's signature scheme is injected
//! (`chain_verify`) — ed25519 in the golden test, sr25519 (the substrate chain key) in production.

use ed25519_dalek::{Signature, Verifier, VerifyingKey};

const DELEGATE: &[u8] = b"mnem-delegate-v1";
const REQUEST: &[u8] = b"mnem-read-req-v1";

/// The on-chain identity `address` authorized `device_pub` until `expiry`, proven by `signature` (made by
/// the chain key — the one cold-key use).
pub struct Delegation {
    pub address: String,
    pub device_pub: String,
    pub expiry: i64,
    pub signature: String,
}

/// A per-request proof: the device key signed `(book, kuri, ts, nonce)`.
pub struct SignedRequest {
    pub book: String,
    pub kuri: String,
    pub ts: i64,
    pub nonce: String,
    pub signature: String,
}

fn join_nl(parts: &[&[u8]]) -> Vec<u8> {
    let mut out = Vec::new();
    for (i, p) in parts.iter().enumerate() {
        if i > 0 {
            out.push(b'\n');
        }
        out.extend_from_slice(p);
    }
    out
}

fn delegation_msg(d: &Delegation) -> Vec<u8> {
    let exp = d.expiry.to_string();
    join_nl(&[DELEGATE, d.address.as_bytes(), d.device_pub.as_bytes(), exp.as_bytes()])
}

fn request_msg(r: &SignedRequest) -> Vec<u8> {
    let ts = r.ts.to_string();
    join_nl(&[REQUEST, r.book.as_bytes(), r.kuri.as_bytes(), ts.as_bytes(), r.nonce.as_bytes()])
}

/// Verify an ed25519 signature given hex pubkey + hex signature.
fn ed25519_verify(pub_hex: &str, msg: &[u8], sig_hex: &str) -> bool {
    let pk_bytes: [u8; 32] = match hex::decode(pub_hex).ok().and_then(|b| b.try_into().ok()) {
        Some(b) => b,
        None => return false,
    };
    let sig_bytes: [u8; 64] = match hex::decode(sig_hex).ok().and_then(|b| b.try_into().ok()) {
        Some(b) => b,
        None => return false,
    };
    match VerifyingKey::from_bytes(&pk_bytes) {
        Ok(vk) => vk.verify(msg, &Signature::from_bytes(&sig_bytes)).is_ok(),
        Err(_) => false,
    }
}

/// Authenticate (not yet authorize): the device signed this request, the chain identity authorized the
/// device, and the request is fresh. Returns the proven `address`, or `None`. `chain_verify(address, msg,
/// sig)` checks the delegation in the address's signature scheme (ed25519 here, sr25519 in production).
pub fn verify_request<F>(req: &SignedRequest, deleg: &Delegation, chain_verify: F, now: i64, max_age: i64) -> Option<String>
where
    F: Fn(&str, &[u8], &str) -> bool,
{
    if !(now - max_age <= req.ts && req.ts <= now + max_age) {
        return None; // stale or future-dated
    }
    if deleg.expiry <= now {
        return None; // delegation expired
    }
    if !chain_verify(&deleg.address, &delegation_msg(deleg), &deleg.signature) {
        return None; // the chain identity did not vouch for this device key
    }
    if !ed25519_verify(&deleg.device_pub, &request_msg(req), &req.signature) {
        return None; // the device key did not sign this request
    }
    Some(deleg.address.clone())
}

/// The full gate: verify the request, then check the proven address is a member of the book on-chain
/// (`is_member(book, address)` — bind to the listener set for reads, the actant set for pushes).
pub fn authorize<F, G>(req: &SignedRequest, deleg: &Delegation, chain_verify: F, is_member: G, now: i64, max_age: i64) -> Option<String>
where
    F: Fn(&str, &[u8], &str) -> bool,
    G: Fn(&str, &str) -> bool,
{
    let addr = verify_request(req, deleg, chain_verify, now, max_age)?;
    if is_member(&req.book, &addr) {
        Some(addr)
    } else {
        None
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    // GOLDEN — Python-minted (content.reqauth) with deterministic ed25519 keys (see ops golden).
    const CHAIN_ADDR: &str = "03a107bff3ce10be1d70dd18e74bc09967e4d6309ba50d5f1ddc8664125531b8";
    const DEV_PUB: &str = "29acbae141bccaf0b22e1a94d34d0bc7361e526d0bfe12c89794bc9322966dd7";
    const DELEG_SIG: &str = "f91279757ba113d6ca8dc3557ffb667cd4959a4d41c3f96644b52bdddba3c9726bf092c60c4431e6cc83cef999879bd927c5ef13fd89c797547031a2c0c4b403";
    const REQ_SIG: &str = "b2d8432cf4994d212fd3e468fab713090372d3238dd38b8d0b1124c17536d3181fdee5a2dc88af5b4208e917b3ab076fd2d8d6f6095de433ce48d3a153370a04";

    fn golden() -> (SignedRequest, Delegation) {
        (
            SignedRequest { book: "BK".into(), kuri: "blake3://abc".into(), ts: 1000, nonce: "n1".into(), signature: REQ_SIG.into() },
            Delegation { address: CHAIN_ADDR.into(), device_pub: DEV_PUB.into(), expiry: 2000, signature: DELEG_SIG.into() },
        )
    }

    // the golden's "chain" key is ed25519 too (the scheme-agnostic seam — prod injects sr25519)
    fn chain_verify(addr: &str, msg: &[u8], sig: &str) -> bool {
        ed25519_verify(addr, msg, sig)
    }

    #[test]
    fn verifies_a_python_minted_signed_request() {
        let (req, deleg) = golden();
        assert_eq!(verify_request(&req, &deleg, chain_verify, 1000, 300), Some(CHAIN_ADDR.to_string()));
    }

    #[test]
    fn authorizes_a_member_and_denies_a_non_member() {
        let (req, deleg) = golden();
        assert_eq!(authorize(&req, &deleg, chain_verify, |b, a| b == "BK" && a == CHAIN_ADDR, 1000, 300), Some(CHAIN_ADDR.to_string()));
        assert_eq!(authorize(&req, &deleg, chain_verify, |_, _| false, 1000, 300), None);
    }

    #[test]
    fn rejects_a_tampered_request() {
        let (mut req, deleg) = golden();
        req.kuri = "blake3://EVIL".into();
        assert_eq!(verify_request(&req, &deleg, chain_verify, 1000, 300), None);
    }

    #[test]
    fn rejects_a_forged_delegation() {
        let (req, mut deleg) = golden();
        deleg.address = "deadbeef".repeat(8); // claim another address; can't re-sign for it
        assert_eq!(verify_request(&req, &deleg, chain_verify, 1000, 300), None);
    }

    #[test]
    fn rejects_stale_and_expired() {
        let (req, deleg) = golden();
        assert_eq!(verify_request(&req, &deleg, chain_verify, 5000, 300), None); // ts 1000 far in the past
        let (req2, mut deleg2) = golden();
        deleg2.expiry = 900; // expired before now=1000
        assert_eq!(verify_request(&req2, &deleg2, chain_verify, 1000, 300), None);
    }
}

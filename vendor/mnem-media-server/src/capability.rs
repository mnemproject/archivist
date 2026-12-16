//! Capability verification (MS-2): the media server verifies, OFFLINE, the short-TTL token the index
//! minted before serving — so the byte path never re-derives the ACL and never calls the index per
//! request. It must match the index's `CapabilityMinter` (services/index/index/capability.py)
//! byte-for-byte:
//!
//! ```text
//! v1.<b64url(payload)>.<b64url(hmac_sha256(key, "v1." + b64url(payload)))>
//! payload = compact, sorted-key JSON {"b": book_uuid, "exp": <unix seconds>, "k": kuri}
//!           (+ "v": "w" on a book WRITE capability; a read token carries no "v")
//! ```
//!
//! **THE VERB.** A token without `v` is a READ grant — every token minted before verbs existed, and every
//! read token since. `"v": "w"` is minted only behind the index's ACTANT gate (`/authorize-write-prefix`),
//! and the accept routes require it: that is what stops a listener's read token pushing bytes. An unknown
//! verb fails verification outright, so a future verb is never mistaken for a weaker one.
//!
//! A capability is NOT a decryption grant — the content key (keywrap) is the separate, real read
//! boundary; the media server only ever moves sealed bytes.

use base64::Engine;
use hmac::{Hmac, Mac};
use sha2::Sha256;

type HmacSha256 = Hmac<Sha256>;
const VERSION: &str = "v1";

/// The BOOK-SCOPE sentinel: a capability whose `k` is this authorizes every kuri in its book, not one.
///
/// Must stay byte-identical to `BOOK_SCOPE` in `services/index/index/capability.py` — this verifier and
/// that minter are one protocol in two languages, and a mismatch here is not a compile error, it is a
/// book that either cannot be read or can be read too widely.
///
/// Unforgeable as a kuri: a real one is `blake3://<hex>` and `Kuri::parse` requires a `://`. The index
/// additionally REFUSES to mint this value through its per-object route, so the wildcard is reachable
/// only behind the book-level ACL.
pub const BOOK_SCOPE: &str = "*";
const B64: base64::engine::general_purpose::GeneralPurpose = base64::engine::general_purpose::URL_SAFE_NO_PAD;

/// What a capability allows. Absent from the token = [`Verb::Read`].
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Verb {
    Read,
    Write,
}

/// A verified grant: `verb` of `kuri` in `book_uuid`, valid until `exp` (unix seconds).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Capability {
    pub book_uuid: String,
    pub kuri: String,
    pub exp: i64,
    pub verb: Verb,
}

impl Capability {
    /// True for a whole-book grant (`kuri` is the [`BOOK_SCOPE`] sentinel).
    pub fn book_scoped(&self) -> bool {
        self.kuri == BOOK_SCOPE
    }

    /// Does this capability authorize reading `kuri`? THE one place that question is answered, so a
    /// book-scoped token and a per-object token cannot drift into two different checks — the same
    /// reason `Capability.covers` exists on the Python side.
    ///
    /// The BOOK is checked separately by the caller and is not weakened here: a book-scoped token names
    /// exactly one book, so it can never reach another book's namespace however many kuris it covers.
    pub fn covers(&self, kuri: &str) -> bool {
        self.book_scoped() || self.kuri == kuri
    }

    /// A WRITE grant — the only kind an accept route may take. A read token never is.
    pub fn allows_write(&self) -> bool {
        self.verb == Verb::Write
    }
}

/// Verifies index-minted capability tokens with a shared HMAC-SHA256 key.
pub struct CapabilityVerifier {
    key: Vec<u8>,
}

impl CapabilityVerifier {
    pub fn new(key: impl Into<Vec<u8>>) -> Self {
        CapabilityVerifier { key: key.into() }
    }

    /// `Some(Capability)` iff the token is well-formed, signed by THIS key, and `now < exp`; else
    /// `None`. Never panics on a bad token (it is untrusted input).
    pub fn verify(&self, token: &str, now: i64) -> Option<Capability> {
        let mut parts = token.split('.');
        let version = parts.next()?;
        let payload_b64 = parts.next()?;
        let sig_b64 = parts.next()?;
        if parts.next().is_some() || version != VERSION {
            return None; // wrong shape or version
        }

        // verify the signature over "v1.<payload>" (constant-time via verify_slice)
        let sig = B64.decode(sig_b64).ok()?;
        let mut mac = HmacSha256::new_from_slice(&self.key).ok()?;
        mac.update(format!("{VERSION}.{payload_b64}").as_bytes());
        mac.verify_slice(&sig).ok()?;

        // decode + parse the payload only after the signature checks out
        let payload = B64.decode(payload_b64).ok()?;
        let v: serde_json::Value = serde_json::from_slice(&payload).ok()?;
        let book_uuid = v.get("b")?.as_str()?.to_string();
        let kuri = v.get("k")?.as_str()?.to_string();
        let exp = v.get("exp")?.as_i64()?;
        let verb = match v.get("v") {
            None => Verb::Read,
            Some(x) => match x.as_str()? {
                "r" => Verb::Read,
                "w" => Verb::Write,
                _ => return None, // an unknown verb is never read as a weaker one
            },
        };
        if now >= exp {
            return None; // expired
        }
        Some(Capability { book_uuid, kuri, exp, verb })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    // GOLDEN token minted by services/index CapabilityMinter(key=[b'0';32], clock=1000) for
    // ("BK", blake3://ab*32, ttl=60) -> exp=1060. Hard-coded so this test FAILS if either side's token
    // format drifts — the cross-language interop contract.
    const GOLDEN: &str = "v1.eyJiIjoiQksiLCJleHAiOjEwNjAsImsiOiJibGFrZTM6Ly9hYmFiYWJhYmFiYWJhYmFiYWJhYmFiYWJhYmFiYWJhYmFiYWJhYmFiYWJhYmFiYWJhYmFiYWJhYmFiYWJhYmFiIn0.UJu55X5Enwrl70tF_uXkLSADupZiL1LVUsdTy1b9qx8";
    const KURI: &str = "blake3://abababababababababababababababababababababababababababababababab";

    // GOLDEN BOOK-SCOPED token, minted by the same Python `CapabilityMinter.mint_book("BK", ttl=60)`
    // at clock=1000. Hard-coded for the same reason as `GOLDEN`: this is one protocol in two languages,
    // and a drift in the sentinel or the payload shape is not a compile error — it is a book that either
    // cannot be read at all or can be read too widely.
    const GOLDEN_BOOK: &str = "v1.eyJiIjoiQksiLCJleHAiOjEwNjAsImsiOiIqIn0.PTGoCDtsA4YOF5l6HXNwR8fJP_y_OI9i6FYFu3Esq6o";

    fn key() -> [u8; 32] {
        [b'0'; 32]
    }

    #[test]
    fn verifies_a_python_minted_token() {
        let cap = CapabilityVerifier::new(key()).verify(GOLDEN, 1030).expect("golden token must verify");
        assert_eq!(cap, Capability { book_uuid: "BK".into(), kuri: KURI.into(), exp: 1060, verb: Verb::Read });
    }

    #[test]
    fn rejects_expired() {
        let v = CapabilityVerifier::new(key());
        assert!(v.verify(GOLDEN, 1060).is_none()); // exactly at exp = expired
        assert!(v.verify(GOLDEN, 9999).is_none());
    }

    #[test]
    fn rejects_wrong_key() {
        assert!(CapabilityVerifier::new([b'1'; 32]).verify(GOLDEN, 1030).is_none());
    }

    #[test]
    fn rejects_tampered_payload() {
        let parts: Vec<&str> = GOLDEN.split('.').collect();
        let forged = format!("{}.{}.{}", parts[0], "eyJiIjoiWFgi", parts[2]); // swapped payload, old sig
        assert!(CapabilityVerifier::new(key()).verify(&forged, 1030).is_none());
    }

    #[test]
    fn rejects_malformed() {
        let v = CapabilityVerifier::new(key());
        for bad in ["", "garbage", "a.b", "v1.x", "v2.a.b", "v1.a.b.c"] {
            assert!(v.verify(bad, 1030).is_none(), "should reject {bad:?}");
        }
    }

    #[test]
    fn verifies_a_python_minted_book_scoped_token() {
        let cap = CapabilityVerifier::new(key())
            .verify(GOLDEN_BOOK, 1030)
            .expect("golden book-scoped token must verify");
        assert_eq!(cap.book_uuid, "BK");
        assert_eq!(cap.exp, 1060);
        assert!(cap.book_scoped(), "the sentinel drifted between the minter and this verifier");
    }

    #[test]
    fn a_book_scoped_capability_covers_any_kuri_in_its_book() {
        let cap = CapabilityVerifier::new(key()).verify(GOLDEN_BOOK, 1030).unwrap();
        assert!(cap.covers(KURI));
        assert!(cap.covers("blake3://cdcdcdcd"));
        assert!(cap.covers("blake3://0000"));
    }

    #[test]
    fn a_per_object_capability_still_covers_only_its_own_object() {
        // the regression that would silently turn every existing token into a book grant
        let cap = CapabilityVerifier::new(key()).verify(GOLDEN, 1030).unwrap();
        assert!(!cap.book_scoped());
        assert!(cap.covers(KURI));
        assert!(!cap.covers("blake3://cdcdcdcd"));
    }

    #[test]
    fn a_book_scoped_capability_is_still_bound_to_one_book() {
        // breadth over objects must not become breadth over books: the serve route compares
        // `cap.book_uuid` to the URL's book, and this asserts the token carries exactly one.
        let cap = CapabilityVerifier::new(key()).verify(GOLDEN_BOOK, 1030).unwrap();
        assert_eq!(cap.book_uuid, "BK");
        assert_ne!(cap.book_uuid, "BK2");
    }

    #[test]
    fn a_book_scoped_capability_expires_and_is_not_forgeable() {
        assert!(CapabilityVerifier::new(key()).verify(GOLDEN_BOOK, 1059).is_some()); // positive control
        assert!(CapabilityVerifier::new(key()).verify(GOLDEN_BOOK, 1060).is_none());
        assert!(CapabilityVerifier::new([b'1'; 32]).verify(GOLDEN_BOOK, 1030).is_none());
    }

    // GOLDEN book WRITE token (Python `mint_book("BK", ttl=60, verb=WRITE)`, clock=1000) and one with an
    // UNKNOWN verb, signed with the same key — the cross-language contract for the verb.
    const GOLDEN_WRITE_BOOK: &str = "v1.eyJiIjoiQksiLCJleHAiOjEwNjAsImsiOiIqIiwidiI6IncifQ.C9OiUkijWVewanJI2egBLBVE-qPml7BRivVxhZ58WpI";
    const GOLDEN_UNKNOWN_VERB: &str = "v1.eyJiIjoiQksiLCJleHAiOjEwNjAsImsiOiIqIiwidiI6IngifQ.SAyW6t_pRhpzvq4zJ-oGLTfulCvK719H32pRvE82M7c";

    #[test]
    fn a_python_minted_WRITE_token_verifies_as_a_write_and_a_read_token_does_not() {
        let v = CapabilityVerifier::new(key());
        let w = v.verify(GOLDEN_WRITE_BOOK, 1030).expect("golden write token must verify");
        assert!(w.allows_write() && w.book_scoped() && w.book_uuid == "BK");
        assert!(!v.verify(GOLDEN_BOOK, 1030).unwrap().allows_write());
        assert!(!v.verify(GOLDEN, 1030).unwrap().allows_write());
    }

    #[test]
    fn an_UNKNOWN_verb_is_refused_rather_than_read_as_a_weaker_one() {
        assert!(CapabilityVerifier::new(key()).verify(GOLDEN_UNKNOWN_VERB, 1030).is_none());
    }

    #[test]
    fn an_explicit_READ_verb_verifies_as_a_read() {
        // Python accepts `"v": "r"` too; both languages must agree on the whole verb set
        const GOLDEN_EXPLICIT_READ: &str = "v1.eyJiIjoiQksiLCJleHAiOjEwNjAsImsiOiIqIiwidiI6InIifQ.96g_EGhMUyHYzNf5DXimrH574q1U3VFSxBH-vjohXCs";
        let cap = CapabilityVerifier::new(key()).verify(GOLDEN_EXPLICIT_READ, 1030).expect("an explicit read verb verifies");
        assert!(!cap.allows_write() && cap.book_scoped());
    }
}

# Extraction compatibility matrix

## Evidence and interpretation

This matrix describes parser behavior established by source inspection and deterministic **synthetic** fixtures, not observed Booking.com behavior. No sanitized authorized Booking.com captures were supplied and no live access was performed. Consequently there is no evidence that any listed selectors, attributes, pagination scheme or JSON-LD fields appear on current Booking.com pages. Confidence below means confidence in the stated code path under synthetic tests, not confidence in live compatibility. Authorized captures should be sanitized of customer data, cookies, credentials and confidential session information, tagged separately from synthetic data, and compared with this matrix before asserting source compatibility. Do not collect captures without independent permission; robots allowance alone is insufficient.

| Representation | Expected fields and method | Limitations | Confidence / evidence |
| --- | --- | --- | --- |
| Property JSON-LD | `application/ld+json`; recognized lodging types and bounded traversal of `@graph`, `itemListElement`, `item`, `mainEntity`; direct metadata such as name, URL, type and coordinates | Fields are conditional. Generic schema metadata does not prove current availability or bookable price. Limits: 64 scripts, 256 KiB per script, 10,000 nodes and depth 40; malformed JSON is rejected diagnostically. | Synthetic parser tests only; live presence unknown. |
| Search JSON-LD / links | Item-list entries and `/hotel/` links yield candidates; subsequent identity/type/location filtering applies | Candidate link is not verified metadata, date coverage, or an offer. Configured search pagination is a template assumption, not an established website contract. | Synthetic tests only; completeness unknown. |
| Property cards | `data-testid="property-card"`, title/link and explicit synthetic attributes; scoped `HTMLParser` prevents card leakage | Attributes are implementation-specific assumptions, not established live fields. A nested or malformed card may be rejected; missing fields are not invented. | Synthetic tests only; live presence unknown. |
| Explicit structured offer | Known property and explicit check-in, checkout, guests, currency, availability, amount, `nightly_room` or `total_stay` semantics, tax inclusion and mandatory-fee inclusion | Generic `Offer`/`AggregateOffer`, promotional or minimum prices, ambiguous locale amounts and unverified context do not establish a valid market quote. Direct representation is required; request context is not blindly inherited. | Synthetic tests only; no authorized page establishes that live offers provide these fields. |
| Synthetic card offer attributes | Card or `nightly-offer` data attributes contain dates, price, guests, currency and availability | Card attributes do not establish pricing convention and tax/fee inclusion; priced offers are rejected rather than assumed valid. | Synthetic tests only. |
| Unavailable representation | Explicit availability false with matching identity and stay context | Missing price or missing markup is not sold out; unsupported representations remain unknown. | Synthetic tests only; live unavailable pages not verified. |
| Error, challenge or redirect page | Transport checks HTTP status, challenge patterns, effective URL and redirect policy before parsing | Challenge signatures cannot detect every access restriction. No challenge is solved, authentication attempted, or prohibited redirect sent intentionally. | Deterministic mocked transport tests; no live test. |
| JavaScript-rendered page | Optional browser returns bounded rendered document for parser interpretation | Subordinate requests are blocked by default; `source.browser_allow_scripts = true` permits bounded first-party scripts, styles, fonts and same-host data requests. Third-party, media, extra document and challenge requests remain blocked. Readiness is not extraction success. | Mocked browser tests; optional authorized integration is separately gated and was not run live. |

`records(..., diagnostics=[])` and `offers(..., diagnostics=[])` can report parser identification, direct/inferred fields, missing fields and rejection reasons. These diagnostics document parser findings, not legal authorization. Network failure, policy denial, unsupported or malformed structure, unavailable information and an explicitly unavailable offer must not be represented as the same event. The adapter's bounded discovery cannot assert an exhaustive market.

## Offline capture verification

Operators who already have independently authorized, sanitized captures can set `source.compatibility_capture_dir` in their profile and run `python3 -m innpred --profile PROFILE --verify-captures`. The command reads only the directory's `.json` files, never fetches a page, and reports accepted and rejected files and the parser representations recognized in accepted bodies. It does not inspect the synthetic fixtures as part of this command: their evidence is separately labelled `inspected: false`. An empty or unconfigured directory returns status `missing`; a rejected capture returns `invalid`. Both exit nonzero. Success means the supplied envelopes passed the checks, not that a website is currently compatible, an offer is valid, or permission has been independently established.

Each file is one JSON object with exactly these fields:

```json
{
  "origin": "https://example.test",
  "authorization_tag": "operator-reference",
  "capture_time": "2025-01-01T12:00:00Z",
  "sanitized": true,
  "page_kind": "property",
  "body": "<html>Operator-supplied sanitized markup</html>"
}
```

This illustrates the envelope only and is not a capture or evidence of any site's behavior. Each capture must include the literal boolean `"sanitized": true`: this is the operator's explicit attestation that they reviewed and sanitized that capture, not a proof or a profile-level bypass. Missing, false, or non-boolean attestations are rejected. `origin` must be a bare HTTP(S) origin without credentials, path, query or fragment; `capture_time` must include a timezone; `page_kind` is `property` or `search`. The authorization tag is an operator reference, not a credential or proof of permission. Do not include headers, cookies, tokens, customer information, or confidential session content. A conservative pattern screen examines all string-valued metadata and the body, including bounded HTML-entity and percent decoding, and rejects common private, credential and session indicators. It can reject benign text, cannot detect all sensitive data, and cannot prove complete sanitization; the report states this limitation. The operator must independently review and sanitize the entire envelope before supplying it. Bodies and authorization tags are not echoed in reports. Captures are bounded to 2 MiB each and 256 files; symlinks and extra envelope fields are rejected. Parser representations are observations of recognized code paths in those supplied bodies only; rejection or absence is not proof that a representation is absent from any website.

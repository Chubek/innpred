# Extraction compatibility matrix

## Evidence and interpretation

This matrix describes parser behavior established by source inspection and deterministic **synthetic** fixtures, not observed Booking.com behavior. No sanitized authorized Booking.com captures were supplied and no live access was performed. Consequently there is no evidence that any listed selectors, attributes, pagination scheme or JSON-LD fields appear on current Booking.com pages. Confidence below means confidence in the stated code path under synthetic tests, not confidence in live compatibility. Authorized captures should be sanitized of customer data, cookies, credentials and confidential session information, tagged separately from synthetic data, and compared with this matrix before asserting source compatibility. Do not collect captures without independent permission; robots allowance alone is insufficient.

Parser code lives in `innpred/parsers.py`; capture inspection lives in `innpred/captures.py`. See [design](design.md) for how parsed records enter normalization, [architecture](architecture.md#policy-coverage-and-scraping-metrics) for how diagnostics and policy evidence propagate, and [limitations](limitations.md) for the operator caveats.

## Parser representation matrix

| Representation | Expected fields and method | Limitations | Representative diagnostics | Confidence / evidence |
| --- | --- | --- | --- | --- |
| Property JSON-LD | `application/ld+json`; recognized lodging types and bounded traversal of `@graph`, `itemListElement`, `item`, `mainEntity`; direct metadata such as name, URL, type and coordinates | Fields are conditional. Generic schema metadata does not prove current availability or bookable price. Limits: 64 scripts, 256 KiB per script, 10,000 nodes and depth 40; malformed JSON is rejected diagnostically. | `json_ld` `recognized` with `direct_fields`/`missing_fields`; `rejected` reasons `invalid_json`, `script_count_limit`, `script_size_limit`, `unclosed_script`, `malformed_script`, `node_limit`, `depth_limit`. | Synthetic parser tests only; live presence unknown. |
| Search JSON-LD / links | Item-list entries and `/hotel/` links yield candidates; subsequent identity/type/location filtering applies | Candidate link is not verified metadata, date coverage, or an offer. Configured search pagination is a template assumption, not an established website contract. | `json_ld` records plus `property_link` from a `/hotel/` path; absence is not proof the link is absent. | Synthetic tests only; completeness unknown. |
| Property cards | `data-testid="property-card"`, title/link and explicit synthetic attributes; scoped `HTMLParser` prevents card leakage | Attributes are implementation-specific assumptions, not established live fields. A nested or malformed card may be rejected; missing fields are not invented. | `property_card` `recognized` with `direct_fields` and `missing_fields`; `property_card_attributes` `rejected` with `malformed_card_context`. | Synthetic tests only; live presence unknown. |
| Explicit structured offer | Known property and explicit check-in, checkout, guests, currency, availability, amount, `nightly_room` or `total_stay` semantics, tax inclusion and mandatory-fee inclusion | Generic `Offer`/`AggregateOffer`, promotional or minimum prices, ambiguous locale amounts and unverified context do not establish a valid market quote. Direct representation is required; request context is not blindly inherited. | `offer`/`json_ld_offer` `recognized`; `rejected` reasons include `aggregate_offer`, `missing_or_invalid_stay`, `incompatible_price_semantics`, `conflicting_offer_fields`, `invalid_rate_terms`, `unsupported_price_unit`, `unsupported_price_type`, `ambiguous_price_components`, `missing_or_invalid_party_size`, `missing_or_invalid_currency`, `conflicting_availability`, `missing_or_invalid_availability`, `missing_invalid_or_ambiguous_price`, `unavailable_with_price`, `unverified_price_components`, `excluded_or_conflicting_price_components`, `unspecified_price_semantics`, `missing_property_identity`, `node_limit`. | Synthetic tests only; no authorized page establishes that live offers provide these fields. |
| Synthetic card offer attributes | Card or `nightly-offer` data attributes contain dates, price, guests, currency and availability | Card attributes do not establish pricing convention and tax/fee inclusion; priced offers are rejected rather than assumed valid. | `property_card_attributes` offer diagnostics; malformed card context drops its offers. | Synthetic tests only. |
| Unavailable representation | Explicit availability false with matching identity and stay context | Missing price or missing markup is not sold out; unsupported representations remain unknown. | `offer` `recognized` with `available=false`; `unavailable_with_price` rejects a priced unavailable offer. | Synthetic tests only; live unavailable pages not verified. |
| Error, challenge or redirect page | Transport checks HTTP status, challenge patterns, effective URL and redirect policy before parsing | Challenge signatures cannot detect every access restriction. No challenge is solved, authentication attempted, or prohibited redirect sent intentionally. | Transport errors, not parser diagnostics: `policy_denied`, `challenge`, `rate_limited`, `invalid_response`, `permanent_http`, `transient_transport`, `budget_exhausted`. | Deterministic mocked transport tests; no live test. |
| JavaScript-rendered page | Optional browser returns bounded rendered document for parser interpretation | Subordinate requests are blocked by default; `source.browser_allow_scripts = true` permits bounded first-party scripts, styles, fonts and same-host data requests. Third-party, media, extra document and challenge requests remain blocked. Readiness is not extraction success. | Browser readiness selector and `network_attempts`/`blocked_resources`; parser diagnostics still decide recognition. | Mocked browser tests; optional authorized integration is separately gated and was not run live. |

## Diagnostics semantics

`records(..., diagnostics=[])` and `offers(..., diagnostics=[])` can report parser identification, direct/inferred fields, missing fields and rejection reasons. Passing a list does not change the result shape; it only appends observation dictionaries. A diagnostic entry can contain:

| Key | Meaning |
| --- | --- |
| `parser` | `json_ld`, `property_card`, `property_card_attributes`, `offer`, `json_ld_offer` or `html`. |
| `status` | `recognized` when the code path produced a candidate; `rejected` when it was refused. |
| `reason` | Rejection reason, or a card/HTML reason such as `unclosed_before_next_card`. |
| `direct_fields` | Fields present directly on the record. |
| `inferred_fields` | Fields derived from context; currently empty for these parsers. |
| `missing_fields` | Expected fields that were absent. |
| `inherited_fields` / `inherited_from` | Fields taken from a nested `itemOffered` container. |
| `property_reference` / `property_provenance` | Enclosing record identity and that it came from the enclosing record. |

Diagnostics document parser findings, not legal authorization. `recognized` means the code path matched, not that the offer is valid, bookable, current or comparable. Network failure, policy denial, unsupported or malformed structure, unavailable information and an explicitly unavailable offer must not be represented as the same event. The adapter's bounded discovery cannot assert an exhaustive market.

## Evidence boundaries

- Synthetic fixtures are constructed inputs. They establish deterministic parser behavior only.
- Authorized captures are operator-supplied and sanitized. Their `sanitized: true` attestation is the operator's claim, not a verification by InnPRED.
- `--verify-captures` reports recognized parser representations in the supplied bodies. Absence or rejection is not proof that a representation is absent from any website.
- No command in this repository fetches a page during capture verification.
- No result here establishes live compatibility, permission, bookability, current availability or exhaustive coverage.

## Offline capture verification

Operators who already have independently authorized, sanitized captures can set `source.compatibility_capture_dir` in their profile and run `python3 -m innpred --profile PROFILE --verify-captures`. The command reads only the directory's `.json` files, never fetches a page, and reports accepted and rejected files and the parser representations recognized in accepted bodies. It does not inspect the synthetic fixtures as part of this command: their evidence is separately labelled `inspected: false`. An empty or unconfigured directory returns status `missing`; a rejected capture returns `invalid`. Both exit nonzero. Success means the supplied envelopes passed the checks, not that a website is currently compatible, an offer is valid, or permission has been independently established.

### Capture envelope schema

Each file is one JSON object with exactly these six fields. Unknown fields, missing fields and duplicate JSON keys are rejected.

| Field | Type | Validation |
| --- | --- | --- |
| `origin` | string | Nonempty. Bare `http` or `https` origin: hostname required, no username/password, path empty or `/`, no query, no fragment, port 1–65535 if present. No characters below U+0021, DEL or backslash (so no spaces). |
| `authorization_tag` | string | Nonempty, at most 256 characters, no control characters. An operator reference, not a credential or proof of permission. |
| `capture_time` | string | Timezone-aware ISO-8601 timestamp. A date-only value or naive timestamp is rejected. |
| `sanitized` | boolean | Must be the literal JSON `true`. `false`, `1`, `"true"` and a missing value are rejected. |
| `page_kind` | string | Exactly `property` or `search`. |
| `body` | string | Nonempty text with no NUL byte. The whole file is capped at 2 MiB. |

Additional limits: at most 256 `.json` files; symlinks and non-regular files are rejected; only top-level `*.json` files are considered. The report never echoes a body or an authorization tag.

### Per-capture sanitization attestation

Each capture must include the literal boolean `"sanitized": true`. This is the operator's explicit attestation that they reviewed and sanitized that capture, not a proof or a profile-level bypass. There is no profile-wide flag that substitutes for it. Missing, false, or non-boolean attestations are rejected per file.

### Conservative privacy screen

A pattern screen examines all string-valued metadata and the body. It applies bounded HTML-entity and percent decoding (up to four rounds) before matching, so encoded indicators such as `pass&#119;ord`, `email%3D...` and `pass%2577ord` are also caught. It rejects common credential, session and personal-data indicators, including cookie/authorization headers, passwords, secrets, API keys, access/refresh tokens, session and CSRF tokens, card numbers, guest/customer names, email addresses, phone numbers, bearer/basic credentials, common provider token prefixes and PEM private keys.

The screen is deliberately conservative:

- It can reject benign text that merely contains a matching word or address-like string.
- It cannot detect every secret or personal datum, especially data that does not match a known pattern.
- It cannot prove complete sanitization.
- The operator must independently review and sanitize the entire envelope before supplying it.

### Worked valid capture example

The following is a constructed envelope, not a capture or evidence of any site's behavior. It contains no real customer, session or credential data.

```json
{
  "origin": "https://example.test",
  "authorization_tag": "operator-reference-1",
  "capture_time": "2025-01-01T12:00:00+00:00",
  "sanitized": true,
  "page_kind": "property",
  "body": "<div data-testid=\"property-card\"><a href=\"/hotel/a\">A</a></div>"
}
```

For this body the report records `property_card` and `property_link` as recognized representations, keeps `synthetic_fixtures.inspected` false, and states that no live compatibility is established. The authorization tag and body are not included in the report.

### Representative rejection examples

| Envelope change | Result |
| --- | --- |
| `origin` = `https://user:pass@example.test` | `invalid origin` |
| `origin` = `https://example.test/?session=1` | `invalid origin` |
| `origin` = `file:///tmp/a` | `invalid origin` |
| `origin` = `https://customername.example.test` | `origin contains private, credential or session data indicators` |
| `authorization_tag` = `""` | `invalid authorization tag` |
| `authorization_tag` = `"Bearer secret"` | `authorization_tag contains private, credential or session data indicators` |
| `capture_time` = `"2025-01-01"` | `capture_time must be a timezone-aware ISO timestamp` |
| `sanitized` = `false` or `1` | `sanitized must be true: explicit operator sanitization attestation required` |
| `page_kind` = `"login"` | `page_kind must be property or search` |
| `body` = `""` | `body must be nonempty text` |
| `body` contains `password`, `Set-Cookie`, `session_id`, `Authorization: Bearer`, an email address or `api_key` | `body contains private, credential or session data indicators` |
| Missing or extra field | `capture must contain exactly origin, authorization_tag, capture_time, sanitized, page_kind, body` |
| Duplicate JSON key | `duplicate JSON key` |
| Invalid JSON | `invalid capture JSON` |
| File larger than 2 MiB | `capture exceeds size limit` |
| Symlink in the capture directory | `capture must be a regular non-symlink file` |
| More than 256 `.json` files | Command-level error: `capture count exceeds limit` |

### Report shape and statuses

`--verify-captures` prints a JSON report with `status`, `authorized_captures` (`accepted`, `rejected`, `representations`, per-file `files`), `synthetic_fixtures` (`inspected: false`, `representations: []`) and an `evidence_note`. Status is `ok` when at least one capture is accepted and none are rejected, `invalid` when any capture is rejected, and `missing` when the directory is unconfigured or contains no `.json` files. A missing or non-directory configured path is a configuration error rather than a report.

See [operations](operations.md) for the profile key and [limitations](limitations.md) for the residual privacy and compatibility caveats.

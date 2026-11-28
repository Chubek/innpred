# InnPRED — Comprehensive Scraping Subsystem Engineering and Remediation Directive

This file is the authoritative work order for the scraping-remediation swarm run. It is committed
so that every isolated worker worktree contains it. Read it in full before starting your task.

## I. Mission and engineering philosophy

**1.** You are acting as a senior software engineer specializing in web information extraction, HTTP semantics, browser automation, data engineering, concurrent systems, and fault-tolerant application architecture. Your assignment is to comprehensively inspect, repair, extend, and harden the website scraping subsystem of InnPRED, located at https://github.com/Chubek/InnPRED.

**2.** Your primary objective is to transform InnPRED's existing Booking.com scraping subsystem into a reliable, maintainable, policy-aware market-data acquisition engine capable of extracting trustworthy accommodation prices from authorized public sources. Do not merely produce an architectural proposal. Implement the necessary changes in the repository.

**3.** Before modifying anything, recursively examine the repository, including its Python modules, C library, configuration files, documentation, examples, tests, and operational scripts. Establish a precise understanding of how discovery, scraping, normalization, forecasting, messaging, and supervision currently interact.

**4.** Pay particular attention to `innpred/sources.py`, `innpred/http.py`, `innpred/browser.py`, `innpred/parsers.py`, `innpred/scrape.py`, `innpred/market.py`, `innpred/config.py`, `innpred/refresh.py`, `innpred/workers.py`, and `innpred/runtime.py`. Treat these as the principal implementation surfaces for the assignment.

**5.** Preserve InnPRED's fundamental engineering identity. Its default Python runtime should remain standard-library-only wherever reasonably possible, with Playwright retained as an optional dependency. Do not introduce Scrapy, Selenium, BeautifulSoup, pandas, NumPy, or large framework dependencies merely for convenience.

**6.** Preserve the existing eight-worker architecture, multiprocessing broker, supervisor, message envelopes, cycle identifiers, mmap blotter, and standalone numerical C ABI. Improve the scraping subsystem within this architecture rather than replacing the entire application with an unrelated implementation.

**7.** Adopt a correctness-first philosophy. An explicitly missing or unverifiable observation is preferable to a fabricated, incorrectly attributed, stale, or semantically ambiguous accommodation price. No scraping improvement should compromise the statistical integrity of the downstream forecasting model.

**8.** Distinguish between successful HTTP retrieval, successful HTML parsing, successful property discovery, successful offer extraction, successful validation, and successful market normalization. These are separate events and must not be conflated into a single generic success indicator.

## II. Investigation and source compatibility

**9.** Conduct a detailed audit of the existing scraping implementation and identify assumptions concerning Booking.com's public HTML structure, structured metadata, property-card attributes, search pagination, navigation behavior, and offer representations. Categorize each assumption according to its reliability and dependence on website-specific implementation details.

**10.** Determine whether the currently supported JSON-LD structures and HTML attributes are actually present in representative, lawfully obtained Booking.com pages. Where authorized live access is unavailable, explicitly acknowledge that limitation and use appropriately captured fixtures instead. Never claim live compatibility solely on the basis of synthetic test data.

**11.** Compare the existing parser's expectations against representative property pages, search-result pages, unavailable-property pages, error pages, and JavaScript-rendered pages. Identify which fields are consistently available, which are conditional, and which assumptions are unsupported by the inspected evidence.

**12.** Create an extraction compatibility matrix documenting each supported page representation, its expected fields, its extraction method, its known limitations, and its confidence level. Store this matrix in the repository documentation and keep it synchronized with the implementation.

**13.** Clearly distinguish information encoded directly in a page from information inferred from its surrounding search context. For example, a displayed price may inherit a date and party-size context from a verified search request, but this inheritance must never occur when the effective page contradicts or fails to establish that context.

**14.** Do not assume that a website's structured metadata necessarily contains its currently bookable prices. Generic Schema.org offers, aggregate offers, promotional prices, historical price references, and descriptive price ranges must not automatically become valid nightly market observations.

**15.** Establish a formal distinction between unsupported page structure, unavailable information, network failure, access restriction, parsing failure, and genuine absence of eligible accommodation offers. Propagate these distinctions through the provider results and diagnostic records.

**16.** Document every material finding from the investigation. Do not silently invent website attributes, internal endpoints, response formats, or scraping capabilities that have not been established through source inspection or authorized fixtures.

## III. HTTP transport remediation

**17.** Thoroughly audit the `PublicHTTP` abstraction. Ensure that the standard-library HTTP transport and the optional browser transport implement a consistent contract for requests, responses, status codes, effective URLs, redirects, failures, retries, and access restrictions.

**18.** Replace string-based exception classification wherever practical with structured exception types or explicit error codes. Introduce distinguishable categories for transient transport failure, permanent HTTP failure, policy denial, rate limiting, challenge detection, invalid response, request-budget exhaustion, and parsing failure.

**19.** Extend the transport result representation to preserve relevant HTTP metadata, including status codes, response headers, effective URLs, redirect information, retrieval timestamps, and response size. Ensure that both `urllib` and Playwright provide equivalent metadata wherever their respective APIs permit it.

**20.** Correct the existing discrepancy whereby browser HTTP failures become generic `FetchError` instances and consequently may bypass the status-specific handling implemented for `urllib`. Equivalent HTTP responses should produce equivalent policy decisions regardless of the transport used.

**21.** Implement bounded retries for genuinely transient failures. Respect valid `Retry-After` headers, use conservative exponential backoff where appropriate, and ensure that retries count toward the request budget. Permanent errors and access restrictions must not be treated as ordinary transient failures.

**22.** Ensure that HTTP access-denial responses, authentication requirements, CAPTCHA pages, WAF challenges, and persistent rate-limiting responses terminate or suspend the relevant acquisition cycle. Do not implement CAPTCHA solving, proxy rotation, identity spoofing, or other access-control circumvention mechanisms.

**23.** Review URL normalization and validation for correctness. Reject malformed URLs, credential-bearing URLs, unsupported schemes, prohibited hosts, unsafe redirects, and noncanonical property identifiers. Maintain an explicit distinction between a request URL and the canonical identity of an accommodation property.

**24.** Introduce comprehensive HTTP transport regression tests covering successful responses, malformed responses, connection failures, timeouts, redirects, access restrictions, rate limits, oversized responses, and unexpected content types. Tests should be deterministic and should not require external network access.

## IV. Browser automation and rendered-page acquisition

**25.** Refactor the Playwright transport into a robust optional browser-acquisition component. Retain headless Chromium and make its lifecycle management explicit, ensuring that browser instances, browser contexts, pages, and Playwright resources are properly closed during success, failure, cancellation, and worker shutdown.

**26.** Review the current use of `page.goto()` followed by `page.content()`. Determine whether the configured navigation completion criterion is sufficient for the supported page representations. Introduce bounded readiness checks for expected public page structures rather than assuming that document loading implies usable information is present.

**27.** Avoid arbitrary, excessively long sleep statements. Use bounded, observable readiness conditions tied to the presence of authorized page content, completion of relevant document rendering, or detection of recognized failure states. Every wait operation must have an explicit timeout.

**28.** Preserve the distinction between browser rendering and information extraction. Playwright should retrieve an authorized rendered representation of a page, while the parser should remain responsible for interpreting that representation. Do not unnecessarily duplicate parsing logic inside browser automation code.

**29.** Correct the browser transport's redirect enforcement. The application must enforce its permitted-host and applicable navigation policies before prohibited document requests are sent, rather than relying exclusively on validating the final URL after navigation has already occurred.

**30.** Account for the fact that Chromium can generate multiple HTTP requests during a single page navigation. Introduce explicit accounting for browser-generated network activity, distinguish document navigations from subordinate resources, and establish conservative limits appropriate to the authorized acquisition policy.

**31.** Where compatible with legitimate rendering requirements, avoid unnecessary resource acquisition, such as large media files that are irrelevant to public property metadata. Any resource filtering must be used solely to reduce bandwidth and resource consumption, not to interfere with access restrictions or security mechanisms.

**32.** Implement browser-specific tests for navigation failures, unexpected redirects, challenge detection, HTTP status propagation, page readiness, request accounting, browser cleanup, and cancellation. Use mocked Playwright objects for deterministic tests and provide a separately gated integration test for permitted browser activity.

## V. Robots policies, authorization, and scheduling

**33.** Audit the custom robots.txt implementation against the relevant Robots Exclusion Protocol semantics. Examine user-agent group selection, rule precedence, wildcard matching, end anchors, percent encoding, duplicate groups, empty rules, malformed directives, and unavailable robots documents.

**34.** Make robots-policy enforcement mandatory for the built-in live Booking.com provider unless an explicitly documented, independently authorized integration uses a different acquisition mechanism. Remove or restrict configuration paths that can casually disable policy checks for ordinary public-page scraping.

**35.** Do not treat robots.txt permission as sufficient legal or contractual authorization. Clearly document that operators must independently establish permission to collect and use the relevant information, and that website terms and applicable restrictions remain relevant.

**36.** Ensure that robots.txt retrieval itself follows conservative timeout, redirect, response-size, and hostname restrictions. Cache verified robots policies for a bounded period, while preserving the ability to refresh them when required. An unverifiable policy should produce an explicit policy-related failure state.

**37.** Preserve and improve the persistent `RefreshGate` mechanism. Ensure that daemon invocations, cron invocations, occupancy-triggered activity, worker recovery, and concurrent supervisors cannot unintentionally defeat the configured minimum interval between live acquisition cycles.

**38.** Examine the refresh gate's behavior when its persistent state is malformed, missing unexpectedly, or affected by wall-clock rollback. Prefer conservative, explicitly reported recovery policies rather than automatically allowing repeated acquisition attempts after every state-file failure.

**39.** Separate market-data acquisition frequency from forecasting frequency. A change in the property's reservation count or occupancy should be capable of triggering a new forecast using a sufficiently fresh cached market snapshot without necessarily initiating another website scrape.

**40.** Introduce a structured acquisition-policy state that reports whether fetching is permitted, deferred, rate-limited, blocked, unauthorized, or administratively disabled. Make this information available to the supervisor, audit subsystem, and operator-facing output.

## VI. Property discovery and geographical coverage

**41.** Redesign property discovery so that it does not depend exclusively on the first forecast night's search results. The existing approach can omit properties unavailable on the first night but available on subsequent nights, creating a systematically incomplete comparable-property set.

**42.** Introduce a bounded multi-date discovery strategy that distributes authorized search requests across representative portions of the forecast horizon. Allow the operator to configure a limited discovery schedule while ensuring the global acquisition budget remains enforced.

**43.** Maintain a persistent registry of previously verified comparable properties. Store canonical property identifiers, canonical URLs, property types, coordinates, verification timestamps, room-capacity metadata, and the provenance of each field.

**44.** Ensure that cached property metadata expires or undergoes periodic revalidation according to a configurable freshness policy. A previously observed property should not automatically remain eligible indefinitely after its category, location, or other relevant characteristics become unverifiable.

**45.** Preserve the Haversine-based geographical filtering mechanism. Validate latitude and longitude rigorously, correctly handle malformed and missing coordinates, and maintain explicit distinctions between measured distance, configured coordinates, and coordinates obtained from external metadata.

**46.** Improve accommodation-type normalization through a documented and testable taxonomy. Hotels, hostels, resorts, guesthouses, apartments, bed-and-breakfast establishments, and generic lodging businesses should not be treated as interchangeable merely because their names or metadata appear similar.

**47.** Strengthen canonical property identity and deduplication. Different localized URLs, tracking parameters, redirect aliases, and repeated search-result appearances should not create multiple independent comparable properties. Preserve enough provenance to diagnose identity conflicts.

**48.** Report discovery coverage separately from offer coverage. Include the number of unique properties encountered, verified, rejected, deduplicated, geographically excluded, capacity-excluded, and retained from the persistent registry. Never describe a bounded website search as exhaustive market discovery.

## VII. HTML parsing and structured extraction

**49.** Refactor the custom `HTMLParser` implementation into clearly separated extraction components for structured metadata, property cards, verified contextual information, and explicitly supported offer representations. Keep the resulting architecture understandable without introducing unnecessary framework dependencies.

**50.** Extend JSON-LD traversal to support relevant, evidence-backed Schema.org structures while imposing limits on nesting depth, processed nodes, malformed input, and excessively large embedded documents. Handle invalid JSON gracefully and record meaningful diagnostics.

**51.** Improve the parser's handling of nested HTML elements, repeated property cards, incomplete markup, unusual attribute order, self-closing elements, and malformed documents. Do not allow metadata from one property card to leak into another property's record.

**52.** Where representative authorized HTML demonstrates reliable public price representations beyond the currently supported attributes, implement narrowly scoped extractors for those representations. Document exactly which contextual evidence establishes the extracted price's meaning.

**53.** Introduce explicit price semantics. Distinguish nightly room prices, total stay prices, per-person prices, taxes, mandatory fees, discounts, promotional prices, crossed-out prices, and advertised minimum prices. Only observations compatible with the configured pricing convention should enter the forecasting dataset.

**54.** Implement locale-aware parsing for supported price representations. Account for decimal separators, thousands separators, nonbreaking spaces, currency symbols, currency codes, and Unicode normalization. Reject ambiguous amounts rather than guessing their numerical meaning.

**55.** Preserve the requirement that accommodation offers correspond to a known check-in date, checkout date, party size, currency, availability state, and identifiable property. Where some of this context is inherited from the verified page or request, record the provenance of that inheritance explicitly.

**56.** Introduce extraction diagnostics that identify which parser recognized a record, which fields were extracted directly, which fields were inferred from verified context, which fields were missing, and why an observation was ultimately rejected. These diagnostics should make parser regressions immediately recognizable.

## VIII. Quote collection, integrity, and coverage

**57.** Redesign quote collection to distribute its finite request budget fairly across the forecast horizon. The current sequential approach risks spending a disproportionate share of available requests on early nights, leaving subsequent nights poorly represented or entirely unpriced.

**58.** Implement an explicit request-budget planner. Reserve sufficient capacity for mandatory policy checks, subject-property retrieval, representative discovery, and initial coverage of each forecast night before allocating remaining requests to deeper property-level investigation.

**59.** Prefer acquiring a minimal set of valid observations across as many requested nights as possible before spending substantial resources increasing the sample size of any individual night. Make this coverage strategy configurable and document its statistical implications.

**60.** Introduce strict retrieval-timestamp validation. Require properly formatted timestamps with unambiguous timezone information for internally collected observations, and distinguish timestamps reported by external providers from timestamps generated by InnPRED itself.

**61.** Implement configurable maximum observation ages. A stale price must not silently become a current market observation. When stale data is retained for historical analysis or explicitly permitted fallback forecasting, label it accordingly and propagate its age into quality diagnostics.

**62.** Improve rate-plan and room-type comparability. Where supported information is available, account for room category, occupancy capacity, refundability, breakfast inclusion, tax treatment, and mandatory fees. Do not automatically consider the cheapest available room equivalent to every other property's cheapest room.

**63.** Preserve currency isolation and strengthen it throughout acquisition and normalization. Reject missing or ambiguous currency information unless a verified source-level declaration establishes the currency unambiguously. Never perform implicit currency conversion.

**64.** Introduce per-night coverage reports containing eligible-property counts, observed-property counts, valid offers, rejected offers, unavailable properties, unknown availability, stale observations, request failures, and budget-related omissions. Ensure that missing observations cannot be confused with sold-out accommodation.

## IX. Persistent market-data caching and extensibility

**65.** Implement a persistent market-data cache using the Python standard-library `sqlite3` module, if a persistent database is not already present. Preserve the existing JSON outputs and avoid making the introduction of SQLite an unnecessary breaking change for offline users.

**66.** Design a versioned database schema for property records, acquisition cycles, market observations, quote provenance, parser versions, and coverage diagnostics. Use transactional writes, appropriate uniqueness constraints, indexes, and explicit migration procedures.

**67.** Preserve historical observations rather than simply overwriting each property's latest price. A historical market-data archive is essential for reproducing forecasts, conducting temporal validation, analyzing seasonal behavior, and preventing look-ahead bias in model training.

**68.** Define cache keys using the canonical property identity, stay dates, party size, currency, relevant room and rate-plan characteristics, and observation timestamp. Avoid collapsing semantically different offers into a single cached value.

**69.** Introduce a formal provider interface that separates property discovery, quote acquisition, provider capability declarations, authorization requirements, and coverage semantics. Refactor the existing file, script, and Booking.com providers to conform to this interface without unnecessarily breaking their existing contracts.

**70.** Prepare the architecture for additional independently authorized data sources, including official accommodation APIs, licensed market-data feeds, operator-provided datasets, and other permitted public website adapters. Do not implement undocumented private API access.

**71.** Ensure that provider-specific HTML parsing and network behavior do not contaminate the common normalization and forecasting layers. The downstream model should consume a stable, documented, versioned market-observation representation regardless of the acquisition mechanism.

**72.** Integrate persistent snapshots with the existing multiprocessing architecture. Ensure that recovery and replay cannot produce duplicate observations, partially committed acquisition cycles, or falsely complete market snapshots. Use explicit transaction boundaries and stable cycle identifiers.

## X. Testing, observability, and acceptance criteria

**73.** Construct a comprehensive fixture-based scraping regression suite. Include representative structured metadata, property cards, malformed HTML, missing fields, ambiguous prices, localized prices, unexpected redirects, partial pages, challenge pages, and legitimate unavailable-property representations.

**74.** Introduce authorized, sanitized captured-page fixtures wherever possible. Distinguish these fixtures from synthetic examples in the test metadata and documentation. Do not include private customer information, authentication cookies, credentials, or confidential session data.

**75.** Add deterministic integration tests exercising the complete discovery-to-normalization pipeline, including persistent caching, multi-date discovery, budget allocation, transport equivalence, timestamp validation, cache expiry, and supervisor recovery after interrupted acquisition.

**76.** Extend the mmap blotter and persistent audit records with structured scraping metrics. Record request counts, response categories, extraction yields, parser failures, cache hits, cache misses, stale observations, rejected quotes, policy decisions, acquisition duration, and per-night market coverage.

**77.** Establish explicit acceptance criteria for the improved subsystem: no fabricated offers, no silent currency mixing, no unlabelled stale observations, no access-control circumvention, no prohibited navigation, no uncontrolled retry loops, no request-budget overruns within the defined accounting model, and no false assertions of exhaustive coverage.

**78.** Update `README.md`, `docs/design.md`, `docs/architecture.md`, `docs/operations.md`, `docs/limitations.md`, and all relevant example configurations. Document the new acquisition architecture, configuration options, error taxonomy, database schema, browser behavior, cache semantics, provider interface, and known limitations.

**79.** Execute the complete existing test suite together with all newly introduced tests. Build and verify the optional C library, run the offline smoke test, check backward compatibility of supported configuration files, and examine the resulting forecast, model, audit, and market-cache artifacts. Report actual execution results rather than inventing successful tests.

**80.** Deliver the completed implementation together with a comprehensive engineering report describing the original defects, architectural decisions, modified files, newly introduced components, regression tests, measured results, remaining limitations, and any unresolved live compatibility questions. Prioritize a correct, observable, reproducible, maintainable scraping system over superficial improvements in extraction quantity. The completed InnPRED must be capable of distinguishing what it knows, what it has observed, what it has inferred, what it cannot verify, and what it is not authorized to acquire.

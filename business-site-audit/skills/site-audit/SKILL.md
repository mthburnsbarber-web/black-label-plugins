---
name: business-site-audit
description: "Audits one public business web page through the audit_business_site MCP tool: crawling, indexing, metadata and discovery, with source-linked fixes. Use to audit a page or verify a repair; not for rankings, traffic or browser-rendered design."
---

# Business site audit

Call this plugin's MCP tool `audit_business_site` with the owner's public page URL. It runs on the published server: no local command, sign-in or API key.

## Workflow
1. **Read `status` first.** `inconclusive`: no HTTP response. `partial`: a supporting probe failed. `homepage_unavailable`: a response that is no usable HTML. An unknown probe is never reported as missing or healthy.
2. **Give the first few `top_actions`, in order.** Each has an observed detail, a source URL and a fix. None means the checks found none: invent no score and no generic fix.
3. **Repair when asked and the source is available.** Make the focused change within the authority already given, deploy if authorized, then call the tool again on the live URL and compare the finding.

## Limits
- One public page plus robots.txt and a sitemap. Rankings, traffic, conversions and a script-rendered page's look are not established.
- `blocked_crawlers` reads robots.txt rules. It is no live crawler test and no proof of indexing.
- If the tool cannot be reached, report the connection and resume when it answers; do not replace it with a local script.

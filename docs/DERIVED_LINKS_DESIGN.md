# Derived links architecture

## Problem

A live audit (2026-07-22) of all 143 unique URLs served by `/api/trips` found 45
broken: 14 NXDOMAIN, 30 dead paths, 1 server error. A DNS negative control
passed, so the dead domains are real.

Several dead domains are misspellings of restaurant names whose correctly
spelled domains also do not exist. These URLs were generated as plausible
strings and never verified. Link rot is the smaller half of the problem;
fabrication is the larger half.

## Principle

Store identity, not presentation.

A URL is a presentation artifact: it rots, and it can be fabricated without
detection. "Chez Vrony, Zermatt" is an identity: it is durable, and a wrong
value is obvious to a human reader. The API therefore stores identity and
derives every link at serialization time.

## Consequences

- Derived links cannot rot, because they are rebuilt on every request.
- Derived links cannot be fabricated, because no free-text URL is ever stored.
- A verified human-clicked link is still possible via `booking_url_override`,
  which starts empty and is the only remaining rot surface.

## Evidence

- `docs/observed/spencer_booking_urls.observed.json`
- `docs/observed/spencer_link_health.observed.json`

Both materialized from live data by a session with Azure access. Agents cannot
reach Azure and must consume these artifacts rather than query live systems.

# Cole's Version

Branch: `coles-version`. Design reference: [WVVYReach contact page redesign](https://claude.ai/artifact/2RLDtHwyEEi2wAice6Pn16#page-dcb81aee8d83).

## Design

Warm `#F6F1EE` background, white 24px cards, ink `#141414`, lime `#E4FF3A` for the main action, and an orange-to-pink gradient for identity and score rings. Bricolage Grotesque headings and Inter body text replace the previous monospace and uppercase labels.

The shared navigation exposes Today, Drafts, Contacts, Campaigns, and Find leads. Administrative links are grouped under the account menu and shown according to the existing workspace role. Existing server permissions remain authoritative.

## Screens and behavior

- Today prioritizes waiting drafts, then today's sending budget, campaign totals, recent sends, health, and pipeline stages. The overlapping daily performance chart remains available.
- Drafts groups waiting messages by person, oldest first. The subject and message are editable. Send advances to the next draft after success; skip keeps the draft waiting; discard uses the existing rejection endpoint. Unresolved merge tags and transport errors do not mark a message as sent.
- Contacts provides search, five quick filters, sorting, page size, and a selection bar for existing campaign/list enrollment actions and logged stage changes.
- Contact pages use a consistent six-stage pipeline, a single activity timeline, notes as log entries, persistent tasks, campaign/list membership, and existing follow-up controls. Send records and matching email-thread entries are combined for display without deleting history. Lead-score copy says "Email interaction" because the existing scoring rule counts email touchpoints, not just confirmed opens.
- Campaigns uses cards with real send/reply totals, previews, campaign creation, and the existing default selection action. The email editor remains available and uses the shared theme.
- Find leads groups search and upload under two tabs. Search uses the existing Prospeo controls and API, with advanced filters folded away and a live summary. Setup problems are shown once and dependent controls are disabled. Upload keeps its existing mapping and validation workflow.

## Data and deployment

Migrations add persistent `ContactTask` records and an explicit `note` log type. No contacts, pending drafts, integrations, or history are removed. The development transport guard continues to block email sending. Deployments target only the existing Railway dev environment.

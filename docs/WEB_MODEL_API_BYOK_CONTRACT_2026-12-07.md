# User-supplied model API configuration (BYOK)

Version: 1.0. Date: 2026-12-07. Status: agreed product requirement and implementation contract;
the configuration UI, storage endpoints and worker credential binding are not implemented here.

The user explicitly requires a Web window for their own model API endpoint, key and model.
Normal Web use must consume the selected operator/user configuration, not the developer's key.
This is an outbound model-provider integration, not a public ChemCompass inference API.

## 1. Milestone boundary

M1a remains mapping plus read-only queries. BYOK introduces configuration writes and an explicit
model connectivity test, so deliver it as an M2 prerequisite. Do not quietly add those writes
to an M1a GET handler or advertise the feature before UI, secret storage and task binding work.

v1 remains local-only, with one local operator. This does not establish multi-user credential
isolation: real identity and project authorization are prerequisites for a shared deployment.
`X-Actor` must not select or impersonate a secret owner.

## 2. Configuration window

Entry: application Settings -> Model API. Add a link from a task blocked by missing configuration.

| Field/control | Requirement |
|---|---|
| Configuration name | Operator-readable profile label |
| Protocol | Initially the OpenAI-compatible chat-completion protocol already used by the core |
| Base URL | User supplied; preserve a valid custom path instead of forcing `/v1` |
| API key | Password input; submitted only to the backend; never returned by metadata queries |
| Model ID | Explicit entry; model discovery is optional because not all providers expose it |
| Roles | Conversation/planning, Stage 8 scoring, or both; separately record usage |
| Remember configuration | Explicit storage choice; explain session-only vs remembered behavior |
| Test connection | Explicit user action; at most one bounded minimal model request |
| Save/use | Save or select the profile; saving alone does not run a task or test the model |

After save, show profile name, endpoint host, model, configured-key boolean and last test result
with timestamp. Do not echo the key, including from provider errors. Provide English and Chinese
resources for all added UI strings.

## 3. No developer-key fallback

- A Web conversation/model-scoring request requires an explicitly selected usable profile.
- A missing, cleared, inaccessible or rejected user key blocks the model request with a precise
  error. Never fall back to environment keys, `~/.chemcompass/credentials`, a Hermes profile,
  `runtime/stage8.env`, or the developer's default provider.
- Deterministic planning and non-model stages may remain available without a model key.
- Existing operator CLI configuration remains supported separately. It is not the default
  credential source for ordinary Web users.
- Do not modify global `os.environ` in the shared FastAPI process to switch between profiles.
  In particular, the existing model factory's `override or fallback` behavior must not turn an
  empty Web key into the developer's key.

## 4. Secret persistence and transport

Configuration metadata may be stored in the Web database. The task spec, queue, audit and events
store only opaque profile/config-version/credential references, never the raw API key.

For the local single-operator deployment, remembered secrets may use a backend-owned private
runtime directory, files with mode 0600 and a directory with mode 0700, outside Git and downloadable
artifacts. A shared deployment requires an authenticated-owner secret store before release.
Session-only credentials cannot be recovered after their owning service loses them; affected
tasks must pause for re-entry rather than borrow another key.

Do not store secrets in browser localStorage/sessionStorage, exported reports or client build
variables. Clear the input after saving. Metadata GET never reveals a saved key; an update
distinguishes keep-existing, replace and clear instead of treating an empty field ambiguously.

User-supplied settings are structured data. Do not generate executable shell text from them or
`source`/`eval` browser input. Resolve credentials on the server and pass a private environment
dictionary to the relevant worker/subprocess. API key material must not enter process arguments.

## 5. Task binding

The preview/confirmation records profile ID, immutable configuration version, endpoint, model,
protocol options and approved maximum new calls. It references the secret without exposing it.
Store profile versions separately from the immutable run stage plan where necessary; raising an
approved per-submission cap must not accidentally create a different run.

The worker resolves the exact confirmed profile/version. Edits must not silently change a queued
or running task. If the referenced configuration is unavailable, pause explicitly. Rotation or
deletion of credentials used by active work requires a defined cancel/rebind policy, not a silent
provider switch. Chat and Stage 8 both use this resolver and the same business-tool path.

Preserve the cache binding to source, prompt, endpoint, model and applicable model parameters.
Switching those inputs invalidates the relevant cache; rotating only a key does not put the key
itself into cache hashes or records. Never share private project artifacts across owners.

Use the core's `attempted/succeeded/failed/budget_skipped/remaining/auth_error` counters. A
connection test has its own usage record; it is not counted as a completed route evaluation.
Passing connectivity is not proof that a model's scoring output passes the Stage 8 validator.

## 6. Proposed endpoint capabilities (not existing routes)

| Operation | Behavior |
|---|---|
| List/get profiles | Metadata only; no keys and no outgoing model requests |
| Create/update profile | Validate and store metadata/secret according to the selected policy |
| Select project profile | Bind a project default without changing already-confirmed tasks |
| Test profile | One explicit bounded request using only that profile; record the result safely |
| Delete/revoke profile | Enforce ownership and active-task policy |

API route names and schemas must be finalized alongside the Web action contract. Missing a
profile must not lazily create one from deployment credentials. User-selectable endpoints need
a deployment-specific URL/redirect policy; a hosted service cannot become an unrestricted relay
to private infrastructure. Local-model endpoints are an explicit local-deployment option.

## 7. Acceptance

| ID | Assertion |
|---|---|
| B01 | Plant a developer key in every existing fallback location; with no selected Web profile, no model request is made. |
| B02 | The captured outbound request uses exactly the selected test profile's endpoint, model and key. |
| B03 | Metadata responses, database task rows, events, logs and reports contain no raw key. |
| B04 | Repeated GET, page refresh and Save make zero model requests; Test makes at most one. |
| B05 | Distinct profiles in concurrent tasks never mix credentials; shared-user coverage requires real authentication. |
| B06 | Queued work uses its confirmed configuration version, or pauses if unavailable; it does not silently use new defaults. |
| B07 | 401/403 stops the attempt and presents the correct user configuration; no developer-key fallback follows. |
| B08 | Cache reuse/invalidation follows the bound source/model/endpoint/prompt parameters and cannot expose another owner's results. |
| B09 | Session-only and remembered credentials have explicit, tested restart/resume behavior. |
| B10 | The Stage 8 spending cap applies in the actual worker request path, and final scoring/analysis still uses the existing validators. |

No new provider request is needed to add this contract. Use fake provider credentials/HTTP
fixtures first; a real connectivity or scoring test requires the operator's explicit action.

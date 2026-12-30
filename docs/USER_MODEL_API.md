# Bring your own model API to chemcompass_lg

The LG CLI and Python API accept user-supplied OpenAI-compatible model settings. Configure an
API base URL, model ID and API key once in your own runtime. No built-in provider or developer
key is selected automatically. This is a local, single-operator configuration interface; it is
not an HTTP server or a multi-user secret vault.

## Interactive configuration window

Run from a terminal, with the runtime option BEFORE the command:

```bash
python -m chemcompass.cli --runtime ./runtime model-api configure
```

It asks for the API base URL and model ID, then reads the key using masked input. The key has
no command-line flag, is not echoed, and is absent from the printed metadata. Non-interactive
automation must explicitly use `--key-stdin`; the CLI refuses an unsafe password echo fallback.
Never put a real key into shell history or a public script.

```bash
python -m chemcompass.cli --runtime ./runtime model-api show
python -m chemcompass.cli --runtime ./runtime model-api list

# Optional: this command makes ONE minimal provider request with the selected user's key.
python -m chemcompass.cli --runtime ./runtime model-api test

# Named profiles are supported.
python -m chemcompass.cli --runtime ./runtime model-api configure --profile research
python -m chemcompass.cli --runtime ./runtime --model-profile research plan \
  --request "Check structures" --from smiles --to smiles

# Force deterministic planning without any model call.
python -m chemcompass.cli --runtime ./runtime --no-model plan \
  --request "Check structures" --from smiles --to smiles
```

Configure, show, list and bind make no model request. Plan/ask may use the selected model;
`--no-model` disables model planning. A connectivity test is separate from route evaluation,
and successful connectivity does not prove a model can produce valid Stage 8 scores.

## Explicit migration from an operator env file

Existing CLI deployments may choose to import their own three exported Stage 8 variables:

```bash
source runtime/stage8.env
python -m chemcompass.cli --runtime ./runtime model-api import-stage8-env
```

Import happens only when explicitly requested. Neither normal CLI operation nor a Web request
silently imports that file, a Hermes profile, an OpenAI/DeepSeek environment key, or a home
credential file. Old direct release/operator scripts can still use their existing environment;
managed LG scoring now requires a bound user profile.

## Tasks and independent workers

CLI submissions capture the selected profile NAME AND VERSION in `spec.params.model_api_ref`.
The task database stores only this opaque reference. The key is read by the worker from the
runtime's private profile store. The worker uses the version bound to that task, even after
another CLI process changes the profile's default version.

```bash
python -m chemcompass.cli --runtime ./runtime --model-profile research run \
  --request "Check structures" --project example --run-id run-1 --from smiles --to smiles

# A worker does not select a replacement profile: it resolves each queued task's binding.
python -m chemcompass.cli --runtime ./runtime worker --poll 1
```

The currently selected profile supplies both conversation/planning and the run's scoring
configuration. For an existing idle run with unfinished scoring, explicitly bind the profile:

```bash
python -m chemcompass.cli --runtime ./runtime model-api bind \
  --profile research --job-id JOB_ID
python -m chemcompass.cli --runtime ./runtime approve --job-id JOB_ID --stage selector
```

Binding does not launch work. It rejects active work, preserves the stage plan, and revokes the
old scoring approval. Completed scoring cannot be rebound; use a new run. Rebinding the same
reference is an idempotent no-op. Resume an interrupted graph using its usual approval flow;
for a graph that already returned a blocked result, use the normal resubmission/retry path.

Missing or unreadable bound credentials block scoring with `credentials_missing`, without
spawning the scorer or borrowing another key. Free stages still work without a profile. Worker
subprocesses receive a private environment dictionary; the shared service's `os.environ` is
not modified to switch user credentials. Endpoint/model changes participate in LG scoring
execution identity. Keys themselves never participate in that hash.

## Python configuration entry point

```python
from getpass import getpass
from chemcompass.integrations.provider import ProviderStore, bind_job_profile
from chemcompass.integrations.model import build_chat_model
from chemcompass.services import build_services

store = ProviderStore("./runtime")
profile = store.save(
    "research",
    base_url="https://provider.example/v1",
    model="your-model-id",
    api_key=getpass("Your API key: "),
)
print(profile.public())  # no key
chat = build_chat_model(profile)
services = build_services("./runtime", model_profile="research")
# New jobs submitted through services.jobs capture the selected immutable profile reference.
```

The Web M0 facade explicitly disables the operator-default selection. A later authenticated
Web configuration service can call this store and explicitly bind an authorized profile; a
missing Web profile must not borrow the operator's default. The full Web configuration window
and its authorization/budget confirmation remain a separate integration milestone.

## Storage and protocol limits

- Runtime-local `model_profiles/<name>/<version>.json` files use mode 0600; profile directories
  use 0700. Old versions remain so queued tasks do not silently switch settings.
- These are private local files, not encrypted multi-user storage. Real user authentication,
  ownership enforcement and a suitable secret store are required before shared Web deployment.
- The Git ignore rules exclude `model_profiles/`, even under a custom runtime directory.
- Settings are JSON, not shell input. URL credentials/query strings and key/header newlines are
  rejected. `model-api test` does not follow redirects or automatically retry a failed key.
- First-version scoring keeps the compute core's existing chat-completion/scoring payload,
  including its reasoning options. Not every provider/model supports it; scoring output must
  pass the existing validator. Native non-compatible APIs require a separate transport adapter.
- Conversation requests disable automatic SDK retries. Existing Stage 8 attempt caps and approval
  rules continue to apply; this profile feature does not implement the future Web per-action cap.
- Model requests use the configured external provider's account/quota. LG has no developer-key
  fallback; no model is needed for deterministic planning and non-model compute stages.

#!/usr/bin/env python3
"""Print (or write) the CHEMCOMPASS_STAGE8_* variables for a Hermes profile.

Stage 8 talks to an OpenAI-compatible endpoint (`<API_URL>/chat/completions`); it does not read a
Hermes profile itself. This helper copies the profile's custom provider into the three variables
so a run uses the same model the agent is using.

    eval "$(python tools/stage8_env.py)"                    # active profile, chemcompass
    python tools/stage8_env.py --profile <profile-name>  # any of your own saved profiles
    python tools/stage8_env.py --write runtime/stage8.env   # 0600 file, never printed
"""
from __future__ import annotations

import argparse
import os
import stat
import sys
from pathlib import Path

PROFILE_ROOT = Path.home() / ".hermes" / "profiles"


def provider_for(profile: str, provider_name: str | None = None) -> dict:
    import yaml

    config = PROFILE_ROOT / profile / "config.yaml"
    if not config.is_file():
        raise SystemExit("no config for profile %r at %s" % (profile, config))
    payload = yaml.safe_load(config.read_text(encoding="utf-8")) or {}
    candidates = payload.get("custom_providers") or []
    if provider_name:
        candidates = [c for c in candidates if c.get("name") == provider_name]
    for candidate in candidates:
        base_url, api_key, model = candidate.get("base_url"), candidate.get("api_key"), candidate.get("model")
        if isinstance(model, dict):                       # {"default": "...", "provider": "..."}
            model = model.get("default")
        if base_url and api_key and model:
            return {"profile": profile, "name": candidate.get("name"), "base_url": base_url,
                    "api_key": api_key, "model": model}
    default = payload.get("model") or {}
    raise SystemExit("profile %r has no usable custom provider (model=%r)" % (profile, default))


def as_exports(provider: dict) -> str:
    return "\n".join([
        "export CHEMCOMPASS_STAGE8_API_URL='%s'" % provider["base_url"],
        "export CHEMCOMPASS_STAGE8_API_KEY='%s'" % provider["api_key"],
        "export CHEMCOMPASS_STAGE8_MODEL='%s'" % provider["model"],
    ])


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", default=os.environ.get("CHEMCOMPASS_STAGE8_PROFILE", "chemcompass"))
    parser.add_argument("--provider", default=None)
    parser.add_argument("--write", default=None, help="write the exports to this file (0600)")
    parser.add_argument("--print-model", action="store_true", help="print only the model id")
    args = parser.parse_args(argv)

    provider = provider_for(args.profile, args.provider)
    if args.print_model:
        print(provider["model"])
        return 0
    exports = as_exports(provider)
    if args.write:
        path = Path(args.write)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(exports + "\n", encoding="utf-8")
        path.chmod(stat.S_IRUSR | stat.S_IWUSR)
        print("wrote %s (model %s)" % (path, provider["model"]))
        return 0
    print(exports)
    return 0


if __name__ == "__main__":
    sys.exit(main())

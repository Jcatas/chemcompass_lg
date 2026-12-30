import os
import re
import json
import hashlib
from pathlib import Path
from typing import Optional

from agents import function_tool
from playwright.async_api import async_playwright

try:                                    # code/shared is on sys.path when run through the CLIs
    from browser_launch import launch_chromium_async, launch_mode
except ImportError:                     # direct run: add code/shared next to tools/
    import os as _os, sys as _sys
    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    from browser_launch import launch_chromium_async, launch_mode

try:                                    # credential paths are shared with the release tooling
    from credential_paths import (assert_outside_repo, check_credentials_not_in_repo,
                                  credential_file)
except ImportError:                     # direct run: add code/shared next to tools/
    import os as _os, sys as _sys
    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    from credential_paths import (assert_outside_repo, check_credentials_not_in_repo,
                                  credential_file)


# =========================
# Fixed paths / config
# =========================

THIS_FILE = Path(__file__).resolve()

# Default project root: project/tools/askcos_search.py -> project
PROJECT_ROOT = THIS_FILE.parents[1]

# Session state NEVER lives in the repository (23rd-review P1-3). The old default walked up
# from the code looking for auth_askcos.json, so it resolved to a path INSIDE the checkout, where
# a login would leave reusable cookies for the next `git add -A` to commit. The default is now
# the shared credential directory; operators can override it with CHEMCOMPASS_ASKCOS_AUTH or by
# passing an explicit path.
ASKCOS_AUTH_FILE = Path(os.environ.get("CHEMCOMPASS_ASKCOS_AUTH")
                        or credential_file("auth_askcos.json")).expanduser()
ASKCOS_BASE_URL = "http://127.0.0.1/"


# =========================
# Helpers
# =========================

def resolve_input_file(path: str) -> Path:
    """
    Resolve the input file path.
    Prefer the original path; if it does not exist, try relative to PROJECT_ROOT.
    """
    p = Path(path)

    if p.is_absolute():
        return p

    if p.exists():
        return p.resolve()

    return (PROJECT_ROOT / p).resolve()


def resolve_output_dir(path: str) -> Path:
    """
    Resolve the output directory.
    Relative paths are always resolved against PROJECT_ROOT, to avoid Agent/Streamlit cwd mismatch.
    """
    p = Path(path)

    if p.is_absolute():
        return p

    return (PROJECT_ROOT / p).resolve()


def sanitize_smiles_filename(smiles: str, max_len: int = 80) -> str:
    """
    Convert a SMILES into a safe filename.
    """
    smiles = str(smiles).strip()

    digest = hashlib.sha1(smiles.encode("utf-8")).hexdigest()[:10]

    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", smiles)
    safe = safe.strip("._")

    if not safe:
        safe = "smiles"

    if len(safe) > max_len:
        safe = safe[:max_len]

    return f"{safe}_{digest}"


def read_smiles_from_txt_file(txt_file: str, max_smiles: int = 0) -> list[str]:
    """
    Read SMILES from a TXT file.
    Default: one SMILES per line.
    Blank lines are ignored.
    Duplicate SMILES are removed with order preserved.
    """
    txt_file = str(txt_file)

    smiles_list = []

    with open(txt_file, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()

            if not line:
                continue

            smiles_list.append(line)

    smiles_list = list(dict.fromkeys(smiles_list))

    if max_smiles and max_smiles > 0:
        smiles_list = smiles_list[:max_smiles]

    return smiles_list


async def fill_askcos_smiles_input(
    page,
    smiles: str,
    timeout_ms: int = 120000,
):
    """
    Fill the ASKCOS SMILES input box.
    Do not use dynamic ids such as #input-v-12.
    """

    candidates = [
        "input[placeholder='SMILES']",
        "input[placeholder*='SMILES' i]",
        "textarea[placeholder*='SMILES' i]",
        "input[aria-label*='SMILES' i]",
        "textarea[aria-label*='SMILES' i]",
    ]

    last_error = None

    for selector in candidates:
        try:
            locator = page.locator(selector).first
            await locator.wait_for(state="visible", timeout=timeout_ms)
            await locator.fill(smiles, timeout=timeout_ms)
            return
        except Exception as e:
            last_error = e

    try:
        await page.screenshot(
            path=str(PROJECT_ROOT / "askcos_input_not_found.png"),
            full_page=True,
        )
    except Exception:
        pass

    raise RuntimeError(
        f"Could not find ASKCOS SMILES input box. Last error: {last_error}"
    )


async def askcos_search_one_smiles_with_page(
    page,
    smiles: str,
    output_json_path: str,
    base_url: str,
    timeout_ms: int = 120000,
    initial_wait_ms: int = 3000,
    build_timeout_ms: int = 300000,
):
    """
    ASKCOS query for a single SMILES.
    """

    await page.goto(
        base_url,
        wait_until="domcontentloaded",
        timeout=timeout_ms,
    )

    await page.wait_for_timeout(initial_wait_ms)

    await fill_askcos_smiles_input(
        page=page,
        smiles=smiles,
        timeout_ms=timeout_ms,
    )

    await page.wait_for_timeout(initial_wait_ms)

    await page.locator("button[data-cy='home-build-tree']").click(
        timeout=timeout_ms
    )

    view_results = page.locator(
        "a[data-cy='home-view-tree-results']"
    ).first

    try:
        await view_results.wait_for(
            state="visible",
            timeout=build_timeout_ms,
        )
    except Exception as e:
        try:
            await page.screenshot(
                path=f"{output_json_path}.view_results_timeout.png",
                full_page=True,
            )
        except Exception:
            pass

        raise RuntimeError(
            f"ASKCOS tree result link did not appear for SMILES: {smiles}"
        ) from e

    await view_results.click(timeout=timeout_ms)

    await page.wait_for_timeout(initial_wait_ms)

    await page.locator(
        "td.v-data-table__td--expanded-row button.v-btn"
    ).first.click(timeout=timeout_ms)

    await page.wait_for_timeout(initial_wait_ms)

    await page.locator("a[data-cy='results-view-trees']").click(
        timeout=timeout_ms
    )

    await page.wait_for_timeout(initial_wait_ms)

    await page.locator("button[data-cy='tree-explorer-save-results']").click(
        timeout=timeout_ms
    )

    await page.wait_for_timeout(initial_wait_ms)

    async with page.expect_download(timeout=timeout_ms) as download_info:
        await page.locator(
            "div.v-overlay__content div[tabindex='-2']"
        ).first.click(timeout=timeout_ms)

    download = await download_info.value
    await download.save_as(output_json_path)


# =========================
# Real implementation
# =========================

async def askcos_batch_search_impl(
    txt_file: str,
    output_dir: str = "example/cas_search_result",
    base_url: str = ASKCOS_BASE_URL,
    storage_state: str = str(ASKCOS_AUTH_FILE),
    headless: bool = False,
    max_smiles: int = 0,
    timeout_ms: int = 120000,
    initial_wait_ms: int = 3000,
    build_timeout_ms: int = 300000,
) -> dict:
    """
    The function that actually performs the ASKCOS batch query.
    When testing in isolation, call this function directly.
    """

    txt_file_path = resolve_input_file(txt_file)
    output_dir_path = resolve_output_dir(output_dir)

    storage_state_path = Path(storage_state).expanduser()

    if not storage_state_path.is_absolute():
        # A relative input means "relative to me", not "relative to the code": resolving it
        # against PROJECT_ROOT is what made a repository-local default look legitimate.
        storage_state_path = (Path.cwd() / storage_state_path).resolve()
    # Reading a session file that lives in a checkout is the same hazard as writing one there:
    # refuse the target before it is opened (24th review, P1-2).
    try:
        assert_outside_repo(storage_state_path, "ASKCOS session file")
    except RuntimeError as exc:
        return {"success": False, "error": str(exc), "storage_state": str(storage_state_path)}

    print("========== ASKCOS TOOL DEBUG ==========")
    print("ASKCOS tool file:", THIS_FILE)
    print("ASKCOS cwd:", Path.cwd())
    print("ASKCOS project root:", PROJECT_ROOT)
    print("ASKCOS txt_file:", txt_file_path)
    print("ASKCOS output_dir:", output_dir_path)
    print("ASKCOS base_url:", base_url)
    print("ASKCOS storage_state:", storage_state_path)
    print("ASKCOS storage_state exists:", storage_state_path.exists())
    print("=======================================")

    if not txt_file_path.exists():
        return {
            "success": False,
            "error": f"TXT file does not exist: {txt_file_path}",
            "txt_file": str(txt_file_path),
            "output_dir": str(output_dir_path),
            "total_smiles": 0,
            "success_count": 0,
            "failed_count": 0,
            "results": [],
        }

    if not storage_state_path.exists():
        # Never let session state live inside a checkout: warn here (or refuse under
        # CHEMCOMPASS_STRICT_CREDENTIALS=1) and point at the credential directory.
        try:
            check_credentials_not_in_repo()
        except RuntimeError as exc:
            return {"success": False, "error": str(exc), "storage_state": str(storage_state_path),
                    "results": [], "success_count": 0, "failed_count": 0, "total_smiles": 0}
        return {
            "success": False,
            "error": f"ASKCOS storage_state file not found: {storage_state_path}",
            "cwd": str(Path.cwd()),
            "project_root": str(PROJECT_ROOT),
            "storage_state": str(storage_state_path),
            "txt_file": str(txt_file_path),
            "output_dir": str(output_dir_path),
            "total_smiles": 0,
            "success_count": 0,
            "failed_count": 0,
            "results": [],
        }

    output_dir_path.mkdir(parents=True, exist_ok=True)

    # Prevent askcos_results/askcos_results when output_dir is already askcos_results
    if output_dir_path.name == "askcos_results":
        askcos_result_dir = output_dir_path
    else:
        askcos_result_dir = output_dir_path / "askcos_results"

    askcos_result_dir.mkdir(parents=True, exist_ok=True)

    summary_path = askcos_result_dir / "askcos_batch_summary.json"

    smiles_list = read_smiles_from_txt_file(
        txt_file=str(txt_file_path),
        max_smiles=int(max_smiles),
    )

    results = []
    success_count = 0
    failed_count = 0

    if not smiles_list:
        summary = {
            "success": True,
            "message": "No SMILES found in TXT file.",
            "txt_file": str(txt_file_path),
            "output_dir": str(askcos_result_dir),
            "total_smiles": 0,
            "processed_count": 0,
            "success_count": 0,
            "failed_count": 0,
            "results": [],
            "summary_path": str(summary_path),
        }

        with open(summary_path, "w", encoding="utf-8") as f:
            json.dump(summary, f, ensure_ascii=False, indent=2)

        return summary

    async with async_playwright() as p:
        browser = await launch_chromium_async(p, headless=bool(headless))

        context = None

        try:
            context = await browser.new_context(
                storage_state=str(storage_state_path),
                accept_downloads=True,
            )

            for index, smiles in enumerate(smiles_list, start=1):
                smiles = str(smiles).strip()

                safe_name = sanitize_smiles_filename(smiles)

                output_json_path = askcos_result_dir / f"{index:04d}_{safe_name}.json"

                item = {
                    "index": index,
                    "smiles": smiles,
                    "status": "failed",
                    "output_json_path": str(output_json_path),
                    "error": None,
                }

                page = None

                try:
                    page = await context.new_page()

                    await askcos_search_one_smiles_with_page(
                        page=page,
                        smiles=smiles,
                        output_json_path=str(output_json_path),
                        base_url=base_url,
                        timeout_ms=int(timeout_ms),
                        initial_wait_ms=int(initial_wait_ms),
                        build_timeout_ms=int(build_timeout_ms),
                    )

                    item["status"] = "success"
                    success_count += 1

                except Exception as e:
                    item["status"] = "failed"
                    item["error"] = repr(e)
                    failed_count += 1

                finally:
                    results.append(item)

                    if page is not None:
                        try:
                            await page.close()
                        except Exception:
                            pass

                    partial_summary = {
                        "success": True,
                        "txt_file": str(txt_file_path),
                        "output_dir": str(askcos_result_dir),
                        "total_smiles": len(smiles_list),
                        "processed_count": len(results),
                        "success_count": success_count,
                        "failed_count": failed_count,
                        "results": results,
                        "summary_path": str(summary_path),
                    }

                    with open(summary_path, "w", encoding="utf-8") as f:
                        json.dump(
                            partial_summary,
                            f,
                            ensure_ascii=False,
                            indent=2,
                        )

        finally:
            if context is not None:
                try:
                    await context.close()
                except Exception:
                    pass

            try:
                await browser.close()
            except Exception:
                pass

    summary = {
        "success": True,
        "txt_file": str(txt_file_path),
        "output_dir": str(askcos_result_dir),
        "total_smiles": len(smiles_list),
        "processed_count": len(results),
        "success_count": success_count,
        "failed_count": failed_count,
        "results": results,
        "summary_path": str(summary_path),
    }

    with open(summary_path, "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)

    return summary


# =========================
# Agent-facing tool
# =========================

@function_tool
async def askcos_batch_search(
    txt_file: str,
    output_dir: str = "example/cas_search_result",
) -> dict:
    """
    Agent-facing ASKCOS batch search tool.

    Important:
    - Agent should only provide txt_file and output_dir.
    - base_url, storage_state and browser settings are fixed internally.
    """

    return await askcos_batch_search_impl(
        txt_file=txt_file,
        output_dir=output_dir,
        base_url=ASKCOS_BASE_URL,
        storage_state=str(ASKCOS_AUTH_FILE),
        headless=True,
        max_smiles=0,
        timeout_ms=120000,
        initial_wait_ms=3000,
        build_timeout_ms=300000,
    )

# asyncio.run(askcos_batch_search(txt_file="example/cas_search_result/no_cas.txt"))

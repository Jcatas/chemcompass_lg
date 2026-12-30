import os
import re
import json
from pathlib import Path
from typing import List, Dict, Any, Optional
import asyncio

from playwright.async_api import async_playwright

try:                                    # code/shared is on sys.path when run through the CLIs
    from browser_launch import launch_chromium_async, launch_mode
except ImportError:                     # direct run: add code/shared next to tools/
    import os as _os, sys as _sys
    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    from browser_launch import launch_chromium_async, launch_mode
try:                                    # credential paths are shared with the release tooling
    from credential_paths import (assert_outside_repo, check_credentials_not_in_repo,
                                  credential_file, prepare_credential_dir, prepare_private_file,
                                  secure_credential_file)
except ImportError:                     # direct run: add code/shared next to tools/
    import os as _os, sys as _sys
    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    from credential_paths import (assert_outside_repo, check_credentials_not_in_repo,
                                  credential_file, prepare_credential_dir, prepare_private_file,
                                  secure_credential_file)
from agents import function_tool


# Session state lives OUTSIDE the repository (23rd-review P1-3). It used to be the relative
# name "auth_sci.json", which landed in whatever directory the process ran from -- the checkout
# -- and a `git add -A` (the release script does exactly that) would have committed live
# SciFinder cookies. Override the directory with CHEMCOMPASS_CREDENTIAL_DIR.
AUTH_FILE = str(credential_file("auth_sci.json"))
TARGET_URL = "https://scifinder-n.cas.org/"


def safe_filename(text: str, max_len: int = 120) -> str:
    """
    Convert a CAS or other string into a safe filename.
    """
    text = str(text).strip()
    text = re.sub(r"[^A-Za-z0-9_.-]+", "_", text)
    text = text.strip("._")

    if not text:
        text = "result"

    if len(text) > max_len:
        text = text[:max_len]

    return text


def extract_cas_list_from_json(json_path: str) -> List[str]:
    """
    Extract CAS numbers from the cas.json produced by sdf_cas_search.

    Your cas.json is usually formatted like:
    {
        "SMILES1": ["50-00-0", "xxx"],
        "SMILES2": ["64-17-5"]
    }

    By default, take the first CAS of each molecule.
    """
    with open(json_path, "r", encoding="utf-8") as f:
        data = json.load(f)

    cas_list = []

    if isinstance(data, dict):
        for _, value in data.items():
            if isinstance(value, list) and len(value) > 0:
                cas = str(value[0]).strip()
                if cas:
                    cas_list.append(cas)

            elif isinstance(value, str):
                cas = value.strip()
                if cas:
                    cas_list.append(cas)

    elif isinstance(data, list):
        for item in data:
            if isinstance(item, str):
                cas = item.strip()
                if cas:
                    cas_list.append(cas)

            elif isinstance(item, dict):
                cas = (
                    item.get("cas")
                    or item.get("CAS")
                    or item.get("cas_number")
                    or item.get("CAS Number")
                )
                if cas:
                    cas_list.append(str(cas).strip())

    # Deduplicate and preserve order
    cas_list = list(dict.fromkeys(cas_list))

    return cas_list


async def is_logged_in(page) -> bool:
    """
    Check whether the SciFinder session is still valid.
    This uses the search box that is reliably present on the home page after login.
    """
    try:
        return await page.locator("#search-text-input").count() > 0
    except Exception:
        return False


async def login(browser, auth_file: str = AUTH_FILE):
    """
    Log in to SciFinder and save the storage_state.

    Notes:
    Do not hard-code the username/password in the source.
    Pass them in via environment variables.
    """
    scifinder_email = os.getenv("SCIFINDER_EMAIL")
    scifinder_sso_username = os.getenv("SCIFINDER_SSO_USERNAME")
    scifinder_password = os.getenv("SCIFINDER_PASSWORD")

    if not scifinder_email:
        raise RuntimeError("Missing environment variable: SCIFINDER_EMAIL")

    if not scifinder_sso_username:
        raise RuntimeError("Missing environment variable: SCIFINDER_SSO_USERNAME")

    if not scifinder_password:
        raise RuntimeError("Missing environment variable: SCIFINDER_PASSWORD")

    # Never let a session file end up inside a checkout. Refuse an in-repo TARGET outright (a
    # relative CHEMCOMPASS_CREDENTIAL_DIR used to resolve into the checkout, and the pre-write
    # scan cannot see a file that does not exist yet -- 24th review, P1-2), warn about leftovers,
    # then make sure the real directory exists.
    auth_file = str(assert_outside_repo(auth_file))
    check_credentials_not_in_repo()
    prepare_credential_dir(Path(auth_file).parent)

    context = await browser.new_context(accept_downloads=True)
    page = await context.new_page()

    await page.goto(
        TARGET_URL,
        wait_until="domcontentloaded",
        timeout=60000,
    )

    # ===== SciFinder login flow; keep it consistent with your existing code =====
    await page.fill("#username", scifinder_email)
    await page.wait_for_timeout(3000)

    await page.click("#continueButton")
    await page.wait_for_timeout(3000)

    await page.click("#federationButton")
    await page.wait_for_timeout(3000)

    await page.fill("#username", scifinder_sso_username)
    await page.wait_for_timeout(3000)

    await page.fill("#password", scifinder_password)
    await page.wait_for_timeout(3000)

    await page.click("#login_submit")
    await page.wait_for_timeout(8000)
    # ==============================================

    # Create the file 0600 BEFORE Playwright fills it: storage_state() truncates an existing
    # file and keeps its mode, so this is what closes the window in which a fresh session file
    # would sit at the umask default (0644). Then verify the mode and complain if it is wrong.
    prepare_private_file(auth_file)
    await context.storage_state(path=auth_file)
    if not secure_credential_file(auth_file):
        print("WARNING: the session file %s could not be proven private (see above); "
              "treat it as compromised if this host has other users" % auth_file)

    return context, page


async def ensure_login(
    browser,
    target_url: str = TARGET_URL,
    auth_file: str = AUTH_FILE,
):
    """
    Prefer an existing auth_file.
    If the session has expired, log in again.
    """
    if os.path.exists(auth_file):
        context = await browser.new_context(
            storage_state=auth_file,
            accept_downloads=True,
        )

        page = await context.new_page()

        await page.goto(
            target_url,
            wait_until="domcontentloaded",
            timeout=60000,
        )

        await page.wait_for_timeout(8000)

        if await is_logged_in(page):
            return context, page

        await context.close()

    context, page = await login(browser, auth_file=auth_file)

    await page.goto(
        target_url,
        wait_until="domcontentloaded",
        timeout=60000,
    )

    await page.wait_for_timeout(5000)

    return context, page


async def click_if_exists(page, selector: str, timeout: int = 5000) -> bool:
    """
    Click if the element exists and is visible.
    Otherwise return False.
    """
    try:
        locator = page.locator(selector).first()
        await locator.wait_for(state="visible", timeout=timeout)
        await locator.click()
        return True
    except Exception:
        return False


async def buyable_search_one_cas(
    page,
    cas: str,
    output_xlsx_path: str,
    target_url: str = TARGET_URL,
    timeout_ms: int = 60000,
    wait_ms: int = 3000,
) -> None:
    """
    Run a SciFinder buyable search for a single CAS and download the results.
    """

    cas = str(cas).strip()

    # Return to the home page before handling each CAS, to avoid page-state pollution
    await page.goto(
        target_url,
        wait_until="domcontentloaded",
        timeout=timeout_ms,
    )

    await page.wait_for_timeout(wait_ms)

    await page.locator("#search-text-input").wait_for(
        state="visible",
        timeout=timeout_ms,
    )

    await page.fill("#search-text-input", cas)

    await page.click("div.search-button-container")

    await page.wait_for_timeout(wait_ms)

    # Some pages may require going into Featured Listing / Commercial Sources
    # If that cannot be found, do not fail outright; keep trying to download.
    await page.locator('a[href*="displayFeaturedListingTab"]').click()

    await page.wait_for_timeout(wait_ms)

    await page.locator(
        "sf-export-share-buttons button[aria-label='Download Results']"
    ).click()

    await page.wait_for_timeout(wait_ms)

    safe_cas = safe_filename(cas)

    await page.fill("#edit-file-name", f"{safe_cas}_result")

    label = page.locator('label[for="xlsx"]')
    await label.wait_for(state="visible", timeout=timeout_ms)
    await label.click()

    async with page.expect_download(timeout=timeout_ms) as download_info:
        await page.locator("button.download-modal-button").click()

    download = await download_info.value
    await download.save_as(output_xlsx_path)


async def buyable_search_impl(
    json_path: str,
    output_dir: Optional[str] = None,
    auth_file: str = AUTH_FILE,
    target_url: str = TARGET_URL,
    headless: bool = True,
    max_cas: int = 0,
    timeout_ms: int = 60000,
    wait_ms: int = 5000,
    resume_from: Optional[str] = None,
) -> dict:
    """
    Batch SciFinder buyable search tool.

    Read CAS numbers from a JSON file and search SciFinder one by one.

    Parameters:
    - json_path: path to cas.json generated by sdf_cas_search
    - output_dir: directory to save downloaded xlsx files
    - auth_file: Playwright storage state file
    - target_url: SciFinder URL
    - headless: whether to run browser in headless mode
    - max_cas: maximum CAS numbers to process, 0 means all
    - timeout_ms: Playwright timeout in milliseconds
    - wait_ms: waiting time between UI steps
    - resume_from: path to a previous buyable_search_summary.json;
      CAS numbers already marked "success" will be skipped.

    Returns:
    - summary dict
    """

    json_path = str(json_path)

    if not os.path.exists(json_path):
        return {
            "ok": False,
            "success": False,
            "error": f"JSON file not found: {json_path}",
            "json_path": json_path,
            "total_cas": 0,
            "processed_count": 0,
            "success_count": 0,
            "failed_count": 0,
            "results": [],
        }

    if output_dir is None:
        base_output_dir = os.path.dirname(os.path.abspath(json_path))
    else:
        base_output_dir = str(output_dir)

    buyable_result_dir = os.path.join(base_output_dir, "buyable_results")
    Path(buyable_result_dir).mkdir(parents=True, exist_ok=True)

    summary_path = os.path.join(
        buyable_result_dir,
        "buyable_search_summary.json"
    )

    try:
        cas_list = extract_cas_list_from_json(json_path)
    except Exception as e:
        return {
            "ok": False,
            "success": False,
            "error": f"Failed to read CAS JSON: {e}",
            "json_path": json_path,
            "output_dir": buyable_result_dir,
            "total_cas": 0,
            "processed_count": 0,
            "success_count": 0,
            "failed_count": 0,
            "results": [],
            "summary_path": summary_path,
        }

    if max_cas and int(max_cas) > 0:
        cas_list = cas_list[:int(max_cas)]

    # === Resume from checkpoint: load already-successful CAS and skip them ===
    succeeded_cas = set()
    if resume_from and os.path.exists(str(resume_from)):
        try:
            with open(str(resume_from), "r", encoding="utf-8") as f:
                prev = json.load(f)
            for r in prev.get("results", []):
                if r.get("status") == "success":
                    succeeded_cas.add(str(r.get("cas", "")).strip())
        except Exception:
            pass  # a read failure does not affect the run

    results = []
    success_count = 0
    failed_count = 0
    skipped_count = 0

    if not cas_list:
        summary = {
            "ok": True,
            "success": True,
            "message": "No CAS numbers found in JSON file.",
            "json_path": json_path,
            "output_dir": buyable_result_dir,
            "total_cas": 0,
            "processed_count": 0,
            "success_count": 0,
            "failed_count": 0,
            "results": [],
            "summary_path": summary_path,
        }

        with open(summary_path, "w", encoding="utf-8") as f:
            json.dump(summary, f, ensure_ascii=False, indent=2)

        return summary

    async with async_playwright() as p:
        browser = await launch_chromium_async(p, headless=bool(headless))

        context = None
        page = None

        try:
            context, page = await ensure_login(
                browser=browser,
                target_url=target_url,
                auth_file=auth_file,
            )

            await page.wait_for_timeout(3000)

            for index, cas in enumerate(cas_list, start=1):
                cas = str(cas).strip()
                safe_cas = safe_filename(cas)

                output_xlsx_path = os.path.join(
                    buyable_result_dir,
                    f"{index:04d}_{safe_cas}_result.xlsx"
                )

                item = {
                    "index": index,
                    "cas": cas,
                    "status": "failed",
                    "output_xlsx_path": output_xlsx_path,
                    "error": None,
                }

                # Resume from checkpoint: skip already-successful CAS
                if cas in succeeded_cas:
                    item["status"] = "skipped"
                    item["error"] = None
                    results.append(item)
                    skipped_count += 1
                    continue

                for attempt in range(1, 3):
                    try:
                        await buyable_search_one_cas(
                            page=page,
                            cas=cas,
                            output_xlsx_path=output_xlsx_path,
                            target_url=target_url,
                            timeout_ms=int(timeout_ms),
                            wait_ms=int(wait_ms),
                        )

                        item["status"] = "success"
                        success_count += 1
                        break

                    except Exception as e:
                        err_str = str(e).lower()
                        is_session_expired = (
                            "sso.cas.org" in err_str
                            or "authorization.oauth2" in err_str
                            or ("timeout" in err_str and "#search-text-input" in err_str)
                        )

                        if is_session_expired and attempt == 1:
                            try:
                                await page.close()
                            except Exception:
                                pass
                            try:
                                await context.close()
                            except Exception:
                                pass

                            try:
                                context, page = await login(
                                    browser=browser,
                                    auth_file=auth_file,
                                )
                                await page.wait_for_timeout(3000)
                                continue
                            except Exception as login_err:
                                item["error"] = (
                                    f"Session expired, re-login failed: {login_err}"
                                )
                                failed_count += 1
                                break
                        else:
                            item["error"] = repr(e)
                            failed_count += 1
                            break

                results.append(item)

                partial_summary = {
                    "ok": True,
                    "success": True,
                    "json_path": json_path,
                    "output_dir": buyable_result_dir,
                    "total_cas": len(cas_list),
                    "processed_count": len(results),
                    "success_count": success_count,
                    "failed_count": failed_count,
                    "skipped_count": skipped_count,
                    "results": results,
                    "summary_path": summary_path,
                }

                with open(summary_path, "w", encoding="utf-8") as f:
                    json.dump(
                        partial_summary,
                        f,
                        ensure_ascii=False,
                        indent=2,
                    )

        finally:
            try:
                if context is not None:
                    await context.close()
            except Exception:
                pass

            try:
                await browser.close()
            except Exception:
                pass

    summary = {
        "ok": True,
        "success": True,
        "json_path": json_path,
        "output_dir": buyable_result_dir,
        "total_cas": len(cas_list),
        "processed_count": len(results),
        "success_count": success_count,
        "failed_count": failed_count,
        "skipped_count": skipped_count,
        "results": results,
        "summary_path": summary_path,
    }

    with open(summary_path, "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)

    return summary

@function_tool
async def buyable_search(
    json_path: str,
    output_dir: str = "example/cas_search_result",
) -> dict:
    """
    Agent-facing Buyable search tool.

    Important:
    - Agent should only provide json_file and output_dir.
    - target_url, auth_file and browser settings are fixed internally.
    """

    return await buyable_search_impl(
        json_path=json_path,
        output_dir=output_dir,
        auth_file=AUTH_FILE,
        target_url=TARGET_URL,
        headless=True,
        max_cas=0,
        timeout_ms=60000,
        wait_ms=5000,
    )
# asyncio.run(buyable_search(json_path='example/cas_search_result/cas.json', headless=False))

import os
import json
import re
import time
import random
import logging
import ssl
import certifi
import requests
import fcntl

from rdkit import Chem
from agents import function_tool
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


class PubChemCircuitOpen(RuntimeError):
    """Raised when the shared PubChem circuit breaker is cooling down."""


RETRY_ERROR_KEYWORDS = [
    # HTTP-level service failures. PubChem answers 502/504 behind its gateway under load;
    # treating those as "not retryable" pushed them straight to Cactus and then into
    # failed.txt (live mol100 run, 2026-12-07).
    "bad gateway",
    "gateway timeout",
    "gateway time-out",
    "time-out",
    "502 server",
    "503 server",
    "504 server",
    "service unavailable",
    "pugrest.serverbusy",
    "tls/ssl connection has been closed",
    "ssl",
    "eof occurred in violation of protocol",
    "connection reset by peer",
    "remote end closed connection",
    "read timed out",
    "max retries exceeded",
    "connection aborted",
    "temporary failure in name resolution",
    "too many requests",
    "server busy",
    "timeout",
    "404",
    "not found",
    "pugrest.notfound",
]


def _state_update(state_path, update_fn):
    """Atomically read/update shared network state across worker processes."""
    os.makedirs(os.path.dirname(state_path), exist_ok=True)
    lock_path = state_path + ".lock"
    with open(lock_path, "a+") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        state = {}
        try:
            with open(state_path, encoding="utf-8") as stream:
                state = json.load(stream)
        except (FileNotFoundError, json.JSONDecodeError):
            pass
        result = update_fn(state)
        with open(state_path, "w", encoding="utf-8") as stream:
            json.dump(state, stream)
        fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
        return result


def _pubchem_gate(state_path, rate_per_sec=2.0):
    """Circuit check + global token-bucket rate limiter across all workers.

    2026-08-12 (maintainer directive): cap PubChem to <=3 req/s shared across the
    20-worker pool, so the upstream server never sees a burst that would
    trigger its own 429/503 circuit. Implemented as a token bucket on the
    shared state file:
      - `pubchem_tokens`: float, current available tokens (starts at rate)
      - `pubchem_last_refill`: unix ts of last refill computation
      - Take 1 token per call; if <1, sleep the exact wait then retry.
    Worst-case wait is 1/rate = 333ms, which is well inside
    `_state_update`'s fcntl critical section.
    """
    import time as _time
    while True:
        now = _time.time()

        def _take(state):
            # 1) circuit still cooling down?
            if state.get("pubchem_open_until", 0) > now:
                return ("circuit", state["pubchem_open_until"] - now)
            # 2) token bucket refill (lazy, continuous)
            last = float(state.get("pubchem_last_refill", now))
            # 2026-08-12: initial burst was rate_per_sec (=3 requests in flight at
            # t=0 across the 20 workers, tripping PubChem's ServerBusy). Cap
            # the burst at 1.0 so the pool ramps up smoothly.
            tokens = float(state.get("pubchem_tokens", 1.0))
            tokens = min(rate_per_sec, tokens + rate_per_sec * max(0.0, now - last))
            state["pubchem_last_refill"] = now
            if tokens >= 1.0:
                state["pubchem_tokens"] = tokens - 1.0
                return ("ok", 0.0)
            state["pubchem_tokens"] = tokens
            # sleep just long enough for the next token
            need = 1.0 - tokens
            return ("wait", need / rate_per_sec)

        verdict, delay = _state_update(state_path, _take)
        if verdict == "ok":
            return
        if verdict == "circuit":
            raise PubChemCircuitOpen("shared PubChem circuit is cooling down")
        # verdict == "wait": sleep then retry
        _time.sleep(min(delay, 1.0))


def _record_pubchem_result(state_path, error=None):
    """Open the shared circuit after five 503/429/network failures."""
    now = time.time()
    def update(state):
        if error is None:
            state["pubchem_consecutive_failures"] = 0
            state["pubchem_open_until"] = 0
            return
        count = int(state.get("pubchem_consecutive_failures", 0)) + 1
        state["pubchem_consecutive_failures"] = count
        if count >= 5:
            # 2026-08-12: 1800s → 300s max. Long cooldowns stall ALL workers for
            # 30 min and cause the "PubChemCircuitOpen" snowball that killed
            # Run 1 — by the time circuit closed, 7 workers had already eaten
            # hundreds of fake failures classified as `failed_*` instead of
            # recoverable `no_cas`.
            state["pubchem_open_until"] = now + min(300, 60 * (count - 4))
    _state_update(state_path, update)


def cactus_lookup(smiles, state_path, timeout=10, spacing=0.5, max_queue_wait=8.0):
    """Serialize Cactus requests with non-blocking lock and bounded queue wait.

    2026-08-12 hardening (Run 1 hang postmortem):
    - Use requests (which covers connect+read+TLS handshake in timeout) instead
      of urllib.request.urlopen whose timeout does NOT include SSL handshake.
    - LOCK_NB: if another worker holds the lock for longer than max_queue_wait,
      give up and return [] so the caller classifies as no_cas rather than
      hanging forever waiting for a stuck peer.
    - Smaller default spacing (0.5s not 2.0s) — 20 workers × 0.5s = 10s max
      queue depth instead of 40s.
    """
    import urllib.parse
    os.makedirs(os.path.dirname(state_path), exist_ok=True)
    lock_path = state_path + ".cactus.lock"
    lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        # Bounded, non-blocking lock acquire — poll every 100ms up to max_queue_wait
        deadline = time.time() + float(max_queue_wait)
        acquired = False
        while time.time() < deadline:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except (BlockingIOError, OSError):
                time.sleep(0.1)
        if not acquired:
            return []  # lock stuck — caller will treat as no_cas

        try:
            state = {}
            try:
                with open(state_path, encoding="utf-8") as stream:
                    state = json.load(stream)
            except (FileNotFoundError, json.JSONDecodeError):
                pass
            wait = max(0.0, float(state.get("cactus_next_allowed", 0)) - time.time())
            # Cap the wait — if the shared clock landed far in the future, don't
            # sleep more than 1 spacing period beyond what's reasonable.
            wait = min(wait, spacing * 2)
            if wait:
                time.sleep(wait)
            state["cactus_next_allowed"] = time.time() + spacing
            with open(state_path, "w", encoding="utf-8") as stream:
                json.dump(state, stream)

            # requests Session covers TCP connect + TLS handshake + read under
            # a single timeout — urllib does NOT (SSL handshake can hang).
            quote_smi = urllib.parse.quote(smiles)
            url = f"https://cactus.nci.nih.gov/chemical/structure/{quote_smi}/cas"
            resp = requests.get(
                url,
                timeout=(3, timeout),  # (connect, read) — connect bounded at 3s
                headers={"User-Agent": "ChemCompass/1.0"},
            )
            resp.raise_for_status()
            content = resp.text.strip()
            return sorted({line.strip() for line in content.splitlines()
                           if re.match(r"^\d{2,7}-\d{2}-\d$", line.strip())})
        finally:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            except OSError:
                pass
    finally:
        try:
            os.close(lock_fd)
        except OSError:
            pass


class TLSHttpAdapter(HTTPAdapter):
    """
    Force the system-recommended TLS and point at the certifi certificate bundle.
    This helps with some TLS/SSL EOF issues.
    """

    def init_poolmanager(self, *args, **kwargs):
        context = ssl.create_default_context(cafile=certifi.where())

        # Force TLS >= 1.2 when the Python version supports it
        if hasattr(ssl, "TLSVersion"):
            context.minimum_version = ssl.TLSVersion.TLSv1_2

        kwargs["ssl_context"] = context
        return super().init_poolmanager(*args, **kwargs)

def flush_logger(logger: logging.Logger, fsync: bool = False):
    """
    Force-flush every handler of the logger.

    fsync=False:
        Only flushes Python-level buffers; usually enough to show logs in real time.

    fsync=True:
        Also forces the OS to sync to disk, which is more real-time but slower.
        Recommended only on errors, at shutdown, and during initialisation.
    """
    for handler in logger.handlers:
        try:
            handler.flush()

            if fsync:
                stream = getattr(handler, "stream", None)
                if stream is not None and not stream.closed:
                    try:
                        os.fsync(stream.fileno())
                    except Exception:
                        pass

        except Exception:
            pass

def close_logger_handlers(logger: logging.Logger):
    """
    Close and remove every handler of the logger.

    This matters in Streamlit, where you may click run several times.
    Leaving old handlers open can duplicate log writes or keep files locked.
    """
    for handler in list(logger.handlers):
        try:
            handler.flush()
            handler.close()
        except Exception:
            pass

        try:
            logger.removeHandler(handler)
        except Exception:
            pass


def log_and_flush(
    logger: logging.Logger,
    level: int,
    message: str,
    fsync: bool = False
):
    """
    Write a log line and flush immediately.

    Usage:
    log_and_flush(logger, logging.INFO, "message")
    log_and_flush(logger, logging.ERROR, "error", fsync=True)
    """
    logger.log(level, message)
    flush_logger(logger, fsync=fsync)

def create_pubchem_session(max_retries: int = 3) -> requests.Session:
    session = requests.Session()

    retry_strategy = Retry(
        total=0,            # disable urllib3-level retry — our Python retry loop handles it
        connect=0,
        read=0,
        status=0,
        backoff_factor=0,
        status_forcelist=[],  # no urllib3 auto-retry, especially not for 503
        allowed_methods=None,
        raise_on_status=False,
    )

    adapter = TLSHttpAdapter(max_retries=retry_strategy)

    session.mount("https://", adapter)
    session.mount("http://", adapter)

    session.headers.update({
        "User-Agent": (
            "Mozilla/5.0 "
            "(compatible; SDF-CAS-Search/1.0; "
            "+https://pubchem.ncbi.nlm.nih.gov)"
        ),
        "Accept": "application/json,text/plain,*/*",
        "Connection": "close",
    })

    return session


def pubchem_get_cids_by_smiles(
    session: requests.Session,
    smiles: str,
    timeout: int = 15
) -> list[int]:
    """
    Query a CID from a SMILES via the PubChem PUG REST API.
    POST is safer than GET because SMILES may contain special characters.

    A 404 under concurrency may be a false negative caused by temporary PubChem load,
    so an exception is raised for the caller's retry logic (instead of returning an empty list).
    """

    url = "https://pubchem.ncbi.nlm.nih.gov/rest/pug/compound/smiles/cids/JSON"

    response = session.post(
        url,
        data={"smiles": smiles},
        timeout=timeout,
        verify=certifi.where(),
    )

    # 404 may be transient under concurrent load — let retry logic handle it
    if response.status_code == 404:
        response.raise_for_status()

    # Some invalid SMILES, or structures PubChem cannot parse, may return 400
    if response.status_code == 400:
        return []

    response.raise_for_status()

    data = response.json()

    raw_cids = data.get("IdentifierList", {}).get("CID", [])

    valid_cids = []

    for cid in raw_cids:
        try:
            cid_int = int(cid)
            if cid_int > 0:
                valid_cids.append(cid_int)
        except Exception:
            continue

    return valid_cids


def pubchem_get_synonyms_by_cid(
    session: requests.Session,
    cid: int,
    timeout: int = 15
) -> list[str]:
    """
    Query synonyms by CID.
    """

    try:
        cid = int(cid)
    except Exception:
        return []

    # A PubChem CID must be greater than 0
    if cid <= 0:
        return []

    url = f"https://pubchem.ncbi.nlm.nih.gov/rest/pug/compound/cid/{cid}/synonyms/JSON"

    response = session.get(
        url,
        timeout=timeout,
        verify=certifi.where(),
    )

    if response.status_code in [400, 404]:
        # 404 may be transient under concurrent load — let retry logic handle it
        response.raise_for_status()

    response.raise_for_status()

    data = response.json()

    info_list = data.get("InformationList", {}).get("Information", [])

    synonyms = []

    for item in info_list:
        synonyms.extend(item.get("Synonym", []))

    return synonyms


def read_smiles_from_sdf(sdf_file: str, logger: logging.Logger) -> list[str]:
    """Extract all unique SMILES from an SDF file (deduplicated, order preserved)."""
    from rdkit import Chem

    suppl = Chem.SDMolSupplier(sdf_file)
    mols = []

    for idx, mol in enumerate(suppl, start=1):
        if mol is None:
            logger.warning(f"Invalid molecule skipped at SDF index: {idx}")
            continue

        try:
            smiles = Chem.MolToSmiles(mol, isomericSmiles=False)
            if smiles:
                mols.append(smiles)
        except Exception as e:
            logger.warning(
                f"Failed to convert molecule at index {idx} to SMILES: {e}"
            )

    mols = list(dict.fromkeys(mols))
    return mols


def read_smiles_from_csv(csv_file: str, logger: logging.Logger) -> list[str]:
    """Read the SMILES column from a CSV file.

    Column name is auto-detected (case-insensitive):
    - prefer "SMILES", "smiles", "Smiles"
    - if none is found, default to the first column
    - skip empty rows and invalid SMILES (e.g. empty strings, whitespace only)
    - deduplicated with order preserved
    """
    import csv

    with open(csv_file, "r", encoding="utf-8-sig") as f:
        # The CSV delimiter is fixed to a comma.
        # Do not use csv.Sniffer() — characters such as the digit '2' in a SMILES
        # would be mis-detected as a delimiter by the heuristic, truncating the SMILES.
        dialect = csv.excel  # comma delimiter

        reader = csv.DictReader(f, dialect=dialect)

        if reader.fieldnames is None:
            raise ValueError(f"CSV file has no header row: {csv_file}")

        fieldnames_lower = {fn.strip().lower(): fn.strip() for fn in reader.fieldnames}

        # Auto-detect the SMILES column
        smiles_col = None
        for candidate in ("smiles", "smi", "canonical_smiles", "isomeric_smiles"):
            if candidate in fieldnames_lower:
                smiles_col = fieldnames_lower[candidate]
                logger.info(f"Auto-detected SMILES column: '{smiles_col}'")
                break

        if smiles_col is None:
            # Default to the first column
            smiles_col = reader.fieldnames[0]
            logger.info(
                f"No SMILES column detected; using first column: '{smiles_col}'"
            )

        mols = []
        for row_num, row in enumerate(reader, start=2):  # header is row 1
            smiles = row.get(smiles_col, "").strip()
            if smiles:
                mols.append(smiles)
            else:
                logger.debug(f"Row {row_num}: empty SMILES skipped")

    if not mols:
        raise ValueError(f"No SMILES found in CSV file: {csv_file}")

    # Deduplicate, keeping first-seen order
    mols = list(dict.fromkeys(mols))

    logger.info(f"Read {len(mols)} unique SMILES from CSV: {csv_file}")
    return mols


LOCAL_CAS_DB_ENV = "CHEMCOMPASS_LOCAL_CAS_DB"


def local_cas_db_candidates() -> list:
    """Candidate locations for the SMILES -> CAS cache, most specific first.

    The shipped copy lives at `code/shared/local_cas_db.json`, i.e. in the PARENT of this module's
    directory (`code/shared/tools/`). The previous code looked in `tools/` and then in
    a sibling directory of the code tree that does not exist in this layout -- so the shipped
    508-entry cache was silently ignored: every molecule went to PubChem (slow, rate-limited,
    failure-prone), and a molecule whose CAS was already known locally ended up in `failed.txt`
    whenever the network refused (web-readiness review, item 1, 2026-09-28).
    """
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = []
    override = os.environ.get(LOCAL_CAS_DB_ENV, "").strip()
    if override:
        candidates.append(override)
    candidates.append(os.path.join(os.path.dirname(here), "local_cas_db.json"))  # code/shared/
    candidates.append(os.path.join(here, "local_cas_db.json"))                   # co-located copy
    return candidates


def load_local_cas_db(logger):
    """Load the cache, or say out loud that there is none. Returns (db, path_or_None)."""
    for path in local_cas_db_candidates():
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    db = json.load(f)
                logger.info("Loaded %d entries from local CAS database: %s" % (len(db), path))
                return db, path
            except Exception as e:
                logger.warning("Failed to load local CAS database %s: %s" % (path, e))
    logger.warning(
        "Local CAS database not found (looked in: %s). Every molecule will be queried over the "
        "network; set %s to point at a cache." % (", ".join(local_cas_db_candidates()), LOCAL_CAS_DB_ENV))
    return {}, None


@function_tool
def sdf_cas_search(
    sdf_file: str = "",
    output_dir: str = "",
    csv_file: str = "",
    max_retries: int = 2,
    retry_delay: float = 5,
    request_delay: float = 0.5,
    timeout: int = 30,
) -> dict:
    sdf_file = str(sdf_file) if sdf_file else ""
    csv_file = str(csv_file) if csv_file else ""
    output_dir = str(output_dir)

    try:
        max_retries = int(max_retries)
        retry_delay = float(retry_delay)
        request_delay = float(request_delay)
        timeout = int(timeout)
    except Exception as e:
        raise ValueError(
            f"Invalid parameters: max_retries={max_retries!r}, "
            f"retry_delay={retry_delay!r}, "
            f"request_delay={request_delay!r}, "
            f"timeout={timeout!r}"
        ) from e

    # At least one input file is required
    if not sdf_file and not csv_file:
        raise ValueError("Either sdf_file or csv_file must be provided")
    if sdf_file and csv_file:
        raise ValueError("Provide only one of sdf_file or csv_file, not both")
    if not output_dir:
        raise ValueError("output_dir is required")

    if csv_file:
        if not os.path.exists(csv_file):
            raise FileNotFoundError(f"CSV file does not exist: {csv_file}")
    else:
        if not os.path.exists(sdf_file):
            raise FileNotFoundError(f"SDF file does not exist: {sdf_file}")

    os.makedirs(output_dir, exist_ok=True)

    json_path = os.path.join(output_dir, "cas.json")
    txt_path = os.path.join(output_dir, "no_cas.txt")
    failed_path = os.path.join(output_dir, "failed.txt")
    log_path = os.path.join(output_dir, "cas_search.log")

    logger = logging.getLogger("sdf_cas_search")
    logger.setLevel(logging.INFO)
    logger.propagate = False

    # Close old handlers to prevent duplicate logs on repeated Streamlit runs
    close_logger_handlers(logger)

    file_handler = logging.FileHandler(
        log_path,
        mode="w",
        encoding="utf-8",
        delay=False,
    )

    formatter = logging.Formatter("%(asctime)s - %(levelname)s - %(message)s")
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)

    session = None

    try:
        logger.info(f"Log file initialized: {log_path}")
        flush_logger(logger, fsync=True)

        mol_found_cas = {}
        mol_no_cas = []
        mol_failed = []

        cas_pattern = re.compile(r"^\d{2,7}-\d{2}-\d$")

        retry_error_keywords = RETRY_ERROR_KEYWORDS

        logger.info(
            f"Reading {'CSV' if csv_file else 'SDF'} file: "
            f"{csv_file or sdf_file}"
        )
        flush_logger(logger)

        if csv_file:
            mols = read_smiles_from_csv(csv_file, logger)
        else:
            mols = read_smiles_from_sdf(sdf_file, logger)

        logger.info(f"Total unique molecules to query: {len(mols)}")
        flush_logger(logger, fsync=True)

        session = create_pubchem_session(max_retries=max_retries)
        # Shared across this Stage 2 parallel run; unrelated to the running Stage 3.
        network_state_path = os.path.join(os.path.dirname(output_dir), ".cas_network_state.json")

        # Load local_cas_db.json (the SMILES -> CAS cache). Never silently ignore it.
        local_db, local_db_path = load_local_cas_db(logger)

        for i, mol in enumerate(mols, start=1):
            mol = str(mol)

            # 1. Try local cache first (0 ms cost, 100% stable)
            if mol in local_db and local_db[mol]:
                cas_list = local_db[mol]
                mol_found_cas[mol] = cas_list
                logger.info(f"[{i}/{len(mols)}] [CACHE] CAS found for {mol}: {cas_list}")
                flush_logger(logger)
                continue

            logger.info(f"[{i}/{len(mols)}] Querying molecule: {mol}")
            flush_logger(logger)

            success = False
            is_404_error = False

            attempt = 0  # 2026-08-12: changed to a while loop; hitting the circuit does not consume an attempt
            while attempt < max_retries:
                attempt += 1
                try:
                    _pubchem_gate(network_state_path)
                    cids = pubchem_get_cids_by_smiles(
                        session=session,
                        smiles=mol,
                        timeout=timeout,
                    )
                    _record_pubchem_result(network_state_path)

                    time.sleep(request_delay)

                    if not cids:
                        # PubChem returned no CID. Fallback to Cactus CIR API before giving up!
                        logger.info(f"[{i}/{len(mols)}] No PubChem CID found. Attempting Cactus CIR fallback...")
                        cactus_cas = []
                        try:
                            cactus_cas = cactus_lookup(mol, network_state_path)
                        except Exception as cactus_e:
                            logger.warning(f"[{i}/{len(mols)}] Cactus CIR fallback failed for {mol}: {cactus_e}")

                        if cactus_cas:
                            mol_found_cas[mol] = cactus_cas
                            logger.info(f"[{i}/{len(mols)}] [CACTUS FALLBACK] CAS found for {mol}: {cactus_cas}")
                            flush_logger(logger)
                        else:
                            mol_no_cas.append(mol + "\n")
                            logger.warning(
                                f"[{i}/{len(mols)}] No PubChem compound and no Cactus CAS found for {mol}"
                            )
                            flush_logger(logger)

                        success = True
                        break

                    valid_cids = []

                    for cid in cids:
                        try:
                            cid_int = int(cid)
                            if cid_int > 0:
                                valid_cids.append(cid_int)
                        except Exception:
                            continue

                    if not valid_cids:
                        # No valid CIDs, attempt Cactus fallback
                        logger.info(f"[{i}/{len(mols)}] No valid CIDs. Attempting Cactus CIR fallback...")
                        cactus_cas = []
                        try:
                            cactus_cas = cactus_lookup(mol, network_state_path)
                        except Exception as cactus_e:
                            logger.warning(f"[{i}/{len(mols)}] Cactus CIR fallback failed for {mol}: {cactus_e}")

                        if cactus_cas:
                            mol_found_cas[mol] = cactus_cas
                            logger.info(f"[{i}/{len(mols)}] [CACTUS FALLBACK] CAS found for {mol}: {cactus_cas}")
                            flush_logger(logger)
                        else:
                            mol_no_cas.append(mol + "\n")
                            logger.warning(
                                f"[{i}/{len(mols)}] No valid PubChem CID and no Cactus CAS found for {mol}. Raw CIDs: {cids}"
                            )
                            flush_logger(logger)

                        success = True
                        break

                    all_synonyms = []

                    for cid in valid_cids[:1]:
                        synonyms = pubchem_get_synonyms_by_cid(
                            session=session,
                            cid=cid,
                            timeout=timeout,
                        )

                        all_synonyms.extend(synonyms)

                        time.sleep(request_delay)

                    cas_list = sorted({
                        s for s in all_synonyms
                        if isinstance(s, str) and cas_pattern.match(s)
                    })

                    if cas_list:
                        mol_found_cas[mol] = cas_list

                        logger.info(
                            f"[{i}/{len(mols)}] CAS found for {mol}: {cas_list}"
                        )
                        flush_logger(logger)

                    else:
                        # PubChem had compound synonyms but no CAS. Fallback to Cactus.
                        logger.info(f"[{i}/{len(mols)}] No CAS in PubChem synonyms. Attempting Cactus CIR fallback...")
                        cactus_cas = []
                        try:
                            cactus_cas = cactus_lookup(mol, network_state_path)
                        except Exception as cactus_e:
                            logger.warning(f"[{i}/{len(mols)}] Cactus CIR fallback failed for {mol}: {cactus_e}")

                        if cactus_cas:
                            mol_found_cas[mol] = cactus_cas
                            logger.info(f"[{i}/{len(mols)}] [CACTUS FALLBACK] CAS found for {mol}: {cactus_cas}")
                            flush_logger(logger)
                        else:
                            mol_no_cas.append(mol + "\n")
                            logger.warning(
                                f"[{i}/{len(mols)}] No CAS found for {mol} in either PubChem or Cactus"
                            )
                            flush_logger(logger)

                    success = True
                    break

                except PubChemCircuitOpen:
                    # 2026-08-12 (maintainer directive): when the shared circuit is open,
                    # the worker used to fall-through to Cactus / failed and
                    # every molecule during the cooldown got wrongly classified
                    # as `failed_*` — this was the Run-1 snowball (1,163 fake
                    # failures that had to be re-queried). Instead, park the
                    # attempt: wait for the circuit to lift, then retry the
                    # SAME molecule. Each PubChemCircuitOpen now costs the
                    # worker nothing but time.
                    try:
                        state = json.loads(open(network_state_path, encoding="utf-8").read())
                        wait_until = float(state.get("pubchem_open_until", 0))
                    except Exception:
                        wait_until = time.time() + 60.0
                    wait_s = max(5.0, wait_until - time.time() + random.uniform(0, 5))
                    logger.warning(
                        f"[{i}/{len(mols)}] PubChem circuit open — waiting {wait_s:.0f}s "
                        f"before retrying {mol} (attempt {attempt}/{max_retries})"
                    )
                    flush_logger(logger)
                    time.sleep(wait_s)
                    attempt -= 1  # refund this attempt — do not count circuit cooldowns
                    continue

                except Exception as e:
                    err_msg = str(e)
                    err_msg_lower = err_msg.lower()
                    if any(token in err_msg_lower for token in
                           ("502", "503", "504", "bad gateway", "gateway timeout",
                            "serverbusy", "too many requests", "429")):
                        _record_pubchem_result(network_state_path, e)

                    # 404 from PubChem: may be transient or genuine "not found"
                    # Retry only once, not max_retries times, to avoid wasting
                    # time on molecules truly absent from PubChem
                    if "404" in err_msg_lower or "not found" in err_msg_lower:
                        if is_404_error:
                            # Already retried 404 once — treat as confirmed absent
                            mol_no_cas.append(mol + "\n")
                            logger.warning(
                                f"[{i}/{len(mols)}] No PubChem compound found for {mol} "
                                f"(404 confirmed after retry)"
                            )
                            flush_logger(logger)
                            success = True
                            break
                        is_404_error = True

                    is_retryable = any(
                        keyword in err_msg_lower
                        for keyword in retry_error_keywords
                    )

                    # --- CRITICAL BUGFIX ---
                    # If we encounter a retryable error (like 503 ServerBusy) on the last attempt,
                    # or if we are about to fail, try the Cactus CIR fallback before declaring failure!
                    if not success and (attempt == max_retries or not is_retryable):
                        logger.info(f"[{i}/{len(mols)}] Query hit severe error/last attempt. Attempting Cactus CIR fallback...")
                        cactus_cas = []
                        try:
                            cactus_cas = cactus_lookup(mol, network_state_path)
                        except Exception as cactus_e:
                            logger.warning(f"[{i}/{len(mols)}] Cactus CIR fallback failed for {mol}: {cactus_e}")

                        if cactus_cas:
                            mol_found_cas[mol] = cactus_cas
                            logger.info(f"[{i}/{len(mols)}] [CACTUS FALLBACK] CAS found for {mol}: {cactus_cas}")
                            flush_logger(logger)
                            success = True
                            time.sleep(request_delay)  # Cactus interval, anti-scraping
                            break

                        # Cactus failed too — add delay before next molecule
                        time.sleep(request_delay)

                    if is_retryable and attempt < max_retries:
                        sleep_time = retry_delay * attempt + random.uniform(0, 1.5)

                        logger.warning(
                            f"[{i}/{len(mols)}] Retryable error for {mol} "
                            f"(attempt {attempt}/{max_retries}). "
                            f"Sleep {sleep_time:.1f}s. Error: {err_msg}"
                        )
                        flush_logger(logger, fsync=True)

                        time.sleep(sleep_time)

                    else:
                        mol_failed.append(mol + "\n")

                        logger.error(
                            f"[{i}/{len(mols)}] Query failed for {mol} "
                            f"after {attempt} attempt(s). Error: {err_msg}"
                        )
                        flush_logger(logger, fsync=True)

                        break

            if not success:
                continue

        with open(json_path, "w", encoding="utf-8") as f:
            json.dump(mol_found_cas, f, ensure_ascii=False, indent=2)

        logger.info(f"CAS results written to: {json_path}")
        flush_logger(logger, fsync=True)

        with open(txt_path, "w", encoding="utf-8") as f:
            f.writelines(mol_no_cas)

        logger.info(f"No-CAS molecules written to: {txt_path}")
        flush_logger(logger, fsync=True)

        with open(failed_path, "w", encoding="utf-8") as f:
            f.writelines(mol_failed)

        logger.info(f"Failed molecules written to: {failed_path}")
        flush_logger(logger, fsync=True)

        logger.info(f"Log file written to: {log_path}")
        logger.info("Processing completed.")
        flush_logger(logger, fsync=True)

        return {
            "json_path": json_path,
            "txt_path": txt_path,
            "failed_path": failed_path,
            "log_path": log_path,
            "mol_num": len(mols),
            "cas_found_num": len(mol_found_cas),
            "no_cas_num": len(mol_no_cas),
            "failed_num": len(mol_failed),
        }

    finally:
        try:
            if session is not None:
                session.close()
        except Exception:
            pass

        flush_logger(logger, fsync=True)
        close_logger_handlers(logger)


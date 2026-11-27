"""
loaders.py – Generic data loading for stocks and crypto.

Stock operations come from:
  1. Degiro-format CSVs dropped in input/        (broker transactions)
  2. Custom stock sources defined in sources.json (RSUs, vests, etc.)

Crypto operations come from:
  1. Exchange CSV exports dropped in input/       (parsed per sources.json)

Everything is normalised and deduplicated before saving.
"""

import fnmatch
import hashlib
import json
import math
import os
import re
import shutil
from collections import Counter
from datetime import date, datetime, timedelta

import pandas as pd

from . import config, schemas


# ─────────────────────────────────────────────────────────────────────────
# Backup helpers
# ─────────────────────────────────────────────────────────────────────────

def _backup_file(src_path: str) -> None:
    """Copy src_path to BACKUP_DIR with today's date suffix, then prune old backups."""
    if not os.path.exists(src_path):
        return
    os.makedirs(config.BACKUP_DIR, exist_ok=True)
    stem = os.path.splitext(os.path.basename(src_path))[0]
    dest = os.path.join(config.BACKUP_DIR, f"{stem}_{date.today().isoformat()}.csv")
    # copy (not copy2): copy2 keeps the source mtime, so a backup of a file
    # untouched for > BACKUP_RETENTION_DAYS was pruned right after creation.
    shutil.copy(src_path, dest)
    _prune_backups(stem)


def _prune_backups(stem: str) -> None:
    """Remove backups for `stem` older than BACKUP_RETENTION_DAYS days."""
    cutoff = datetime.now() - timedelta(days=config.BACKUP_RETENTION_DAYS)
    for fname in os.listdir(config.BACKUP_DIR):
        if not (fname.startswith(stem) and fname.endswith(".csv")):
            continue
        fpath = os.path.join(config.BACKUP_DIR, fname)
        if datetime.fromtimestamp(os.path.getmtime(fpath)) < cutoff:
            os.remove(fpath)

# ─────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────

_NUM_STRIP_RE = re.compile(r"[^0-9.,\-+]")


def _parse_number(x) -> float | None:
    """Parse a number in EU/US/plain format. Returns None if empty/unparseable.

    Rules:
      * currency symbols/letters, spaces (incl. NBSP) and quotes are ignored;
      * "(1.234,56)", "1.234,56-" and "-1.234,56" are negative;
      * when both '.' and ',' appear, the LAST one is the decimal separator
        ("1,234.56" -> 1234.56, "1.234,56" -> 1234.56);
      * a separator repeated several times is a thousands separator
        ("1.234.567" -> 1234567);
      * AMBIGUOUS case, a single separator and nothing else ("1.234" or
        "1,234"): the separator is treated as the DECIMAL point (historical
        convention of this app: "1,5" -> 1.5, "1.234" -> 1.234).
    """
    if x is None or isinstance(x, bool):
        return None
    if isinstance(x, (int, float)):
        f = float(x)
        return f if math.isfinite(f) else None
    s = str(x).strip()
    if s == "" or s.lower() in ("nan", "none", "null"):
        return None
    neg = s.startswith("(") and s.endswith(")")
    s = _NUM_STRIP_RE.sub("", s)
    if "-" in s:
        neg = True
    s = s.replace("-", "").replace("+", "")
    if not s:
        return None
    has_dot, has_comma = "." in s, "," in s
    if has_dot and has_comma:
        dec = "." if s.rfind(".") > s.rfind(",") else ","
        thou = "," if dec == "." else "."
        if s.count(dec) > 1:
            return None
        s = s.replace(thou, "").replace(dec, ".")
    elif has_comma or has_dot:
        sep = "," if has_comma else "."
        if s.count(sep) > 1:
            s = s.replace(sep, "")
        else:
            s = s.replace(sep, ".")
    try:
        v = float(s)
    except ValueError:
        return None
    if not math.isfinite(v):
        return None
    return -v if neg else v


def clean_eu_float(x) -> float:
    """Parse EU ("1.234,56"), US ("1,234.56") or plain ("1234.56") numbers.

    Returns 0.0 for empty/NaN input. For non-empty text that cannot be parsed
    it also returns 0.0 but logs a warning. See `_parse_number` for the rules
    (single-separator ambiguity "1.234" is read as decimal 1.234).
    """
    try:
        if x is None or (not isinstance(x, str) and pd.isna(x)):
            return 0.0
    except (TypeError, ValueError):
        pass
    if isinstance(x, str) and x.strip().lower() in ("", "nan", "none", "null"):
        return 0.0
    v = _parse_number(x)
    if v is None:
        config.get_logger().warning(f"clean_eu_float: no se pudo interpretar {x!r}; se usa 0.0")
        return 0.0
    return v


def _coerce_number_series(s: pd.Series) -> pd.Series:
    """Series -> float with NaN for empty/unparseable values (never raises)."""
    def _one(v):
        n = _parse_number(v)
        return float("nan") if n is None else n
    return s.map(_one).astype(float)


# ─────────────────────────────────────────────────────────────────────────
# Stock operations  (processing/operaciones.csv)
# ─────────────────────────────────────────────────────────────────────────

def load_operations() -> pd.DataFrame:
    """Load the master stock-operations CSV from processing/."""
    path = config.OPERATIONS_FILE
    if not os.path.exists(path):
        return pd.DataFrame(columns=config.OPERATIONS_COLS)

    df = pd.read_csv(path)
    df.columns = [c.strip() for c in df.columns]
    for col in config.OPERATIONS_COLS:
        if col not in df.columns:
            df[col] = None

    df['Date'] = pd.to_datetime(df['Date'], format='%Y-%m-%d', errors='coerce')
    return df.sort_values('Date', kind='mergesort')


def _pending_transaction_files() -> list[str]:
    """Names of CSVs in input/ that are generic Degiro transaction files
    (i.e. NOT matched by any custom stock/crypto source pattern)."""
    input_dir = config.INPUT_DIR
    if not os.path.exists(input_dir):
        return []

    skip_patterns = set()
    for src in config.load_sources().get("stock_sources", []):
        skip_patterns.add(src.get("file_pattern", ""))
    for src in config.load_sources().get("crypto_sources", []):
        skip_patterns.add(src.get("file_pattern", ""))

    def _should_skip(fname: str) -> bool:
        for pat in skip_patterns:
            if pat and fnmatch.fnmatch(fname.lower(), pat.lower()):
                return True
        return False

    return [
        f for f in os.listdir(input_dir)
        if f.lower().endswith('.csv') and not _should_skip(f)
    ]


def _parse_degiro_file(filepath: str) -> pd.DataFrame | None:
    """Read a single Degiro-format CSV and return a normalised DataFrame with
    columns [Date, Product, ISIN, Quantity, Price, Coin, Value, eur].
    Returns None when the column layout is not recognised."""
    log = config.get_logger()
    fname = os.path.basename(filepath)
    df_new = pd.read_csv(filepath)

    # Column mapping (Degiro quirks) ─────────────────────────────
    rename_dict: dict[str, str] = {}
    if 'Value EUR' in df_new.columns:
        rename_dict['Value EUR'] = 'Value'
    elif 'Local value' in df_new.columns and 'Value' not in df_new.columns:
        rename_dict['Local value'] = 'Value'
    if rename_dict:
        df_new.rename(columns=rename_dict, inplace=True)

    # Sort by datetime when Time column exists
    if 'Date' in df_new.columns and 'Time' in df_new.columns:
        df_new['_dt'] = pd.to_datetime(
            df_new['Date'].astype(str) + ' ' + df_new['Time'].astype(str),
            dayfirst=True, errors='coerce',
        )
        df_new = df_new.sort_values('_dt').drop(columns=['_dt'])

    if 'eur' not in df_new.columns:
        df_new['eur'] = 'EUR'

    want = ['Date', 'Product', 'ISIN', 'Quantity', 'Price', 'Coin', 'Value', 'eur']
    required = {'Date', 'Product', 'ISIN', 'Quantity', 'Price', 'Value'}

    if not required.issubset(df_new.columns):
        # Try positional mapping for raw Degiro 17-column format
        if len(df_new.columns) >= 17:
            raw = pd.DataFrame()
            raw['Date']     = df_new.iloc[:, 0]
            raw['Product']  = df_new.iloc[:, 2]
            raw['ISIN']     = df_new.iloc[:, 3]
            raw['Quantity'] = df_new.iloc[:, 6]
            raw['Price']    = df_new.iloc[:, 7]
            raw['Coin']     = df_new.iloc[:, 8]
            raw['Value']    = df_new.iloc[:, 11]
            raw['eur']      = 'EUR'
            df_new = raw
        else:
            msg = f"Saltado {fname}: columnas no reconocidas {df_new.columns.tolist()}"
            print(f"  ⚠️ Skipping {fname}: column mismatch {df_new.columns.tolist()}")
            log.warning(msg)
            return None

    for c in want:
        if c not in df_new.columns:
            df_new[c] = None

    df_f = df_new[want].copy()
    df_f['Date'] = pd.to_datetime(df_f['Date'], dayfirst=True, errors='coerce')
    for col in ['Price', 'Value', 'Quantity']:
        raw_col = df_f[col]
        df_f[col] = _coerce_number_series(raw_col)
        bad = int((df_f[col].isna() & raw_col.notna()
                   & (raw_col.astype(str).str.strip() != "")).sum())
        if bad:
            log.warning(f"_parse_degiro_file: {fname}: {bad} valores no numéricos en '{col}' (NaN)")
    return df_f


def _split_new_vs_dup(df_f: pd.DataFrame, df_ops: pd.DataFrame) -> tuple[list[pd.Series], int]:
    """Split parsed rows into (new_rows, duplicate_count) vs existing df_ops."""
    df_ops['Date']     = pd.to_datetime(df_ops['Date'], errors='coerce')
    df_ops['Quantity'] = pd.to_numeric(df_ops['Quantity'], errors='coerce')
    df_ops['Price']    = pd.to_numeric(df_ops['Price'], errors='coerce')

    new_rows: list[pd.Series] = []
    for _, row in df_f.iterrows():
        match = df_ops[
            (df_ops['Date'] == row['Date'])
            & (df_ops['ISIN'] == row['ISIN'])
            & (df_ops['Quantity'] == row['Quantity'])
            & (df_ops['Price'] == row['Price'])
        ]
        if match.empty:
            new_rows.append(row)
    return new_rows, len(df_f) - len(new_rows)


def preview_new_transactions(df_ops: pd.DataFrame) -> list[dict]:
    """Detect new Degiro transactions in input/ WITHOUT mutating anything
    (no file deletion, no save). Returns one dict per pending file with the
    rows that WOULD be added, for a confirmation preview."""
    result: list[dict] = []
    for fname in _pending_transaction_files():
        filepath = os.path.join(config.INPUT_DIR, fname)
        try:
            df_f = _parse_degiro_file(filepath)
            if df_f is None:
                result.append({
                    "file": fname, "kind": "stock", "error":
                    "Formato de columnas no reconocido.", "entries": [],
                })
                continue
            new_rows, n_dup = _split_new_vs_dup(df_f, df_ops.copy())
            entries = [
                {
                    "date": (r['Date'].strftime('%Y-%m-%d')
                             if pd.notna(r['Date']) else str(r['Date'])),
                    "product": None if pd.isna(r['Product']) else str(r['Product']),
                    "isin": None if pd.isna(r['ISIN']) else str(r['ISIN']),
                    "quantity": None if pd.isna(r['Quantity']) else round(float(r['Quantity']), 6),
                    "price": None if pd.isna(r['Price']) else round(float(r['Price']), 5),
                    "coin": None if pd.isna(r.get('Coin')) else str(r['Coin']),
                    "value": None if pd.isna(r['Value']) else round(float(r['Value']), 2),
                }
                for r in new_rows
            ]
            result.append({
                "file": fname, "kind": "stock",
                "rows_read": len(df_f), "new": len(new_rows), "duplicates": n_dup,
                "entries": entries,
            })
        except Exception as e:
            config.get_logger().error(f"preview_new_transactions: {fname}: {e}")
            result.append({"file": fname, "kind": "stock",
                           "error": "No se pudo leer el archivo (ver ingesta.log).", "entries": []})
    return result


def process_new_transactions(df_ops: pd.DataFrame) -> pd.DataFrame:
    """
    Scan input/ for new Degiro-format CSV files, deduplicate against
    existing df_ops, concatenate, sort and return the updated DF.
    Processed files are deleted from input/.

    Files matching any custom stock-source pattern or any crypto-source
    pattern in sources.json are skipped here (they have their own loader).
    """
    if not os.path.exists(config.INPUT_DIR):
        print("ℹ️  input/ folder does not exist.")
        return df_ops

    csv_files = _pending_transaction_files()
    if not csv_files:
        print("ℹ️  No new transaction files in input/.")
        return df_ops

    log = config.get_logger()
    print(f"📂 Found {len(csv_files)} transaction file(s) in input/...")
    new_rows: list[pd.Series] = []

    for fname in csv_files:
        filepath = os.path.join(config.INPUT_DIR, fname)
        try:
            df_f = _parse_degiro_file(filepath)
            if df_f is None:
                continue

            file_new_rows, n_dup = _split_new_vs_dup(df_f, df_ops)
            n_added = len(file_new_rows)
            new_rows.extend(file_new_rows)

            os.remove(filepath)
            print(f"  ✅ Processed & deleted: {fname}")
            log.info(
                f"process_new_transactions: archivo={fname} "
                f"filas_leídas={len(df_f)} nuevas={n_added} duplicadas={n_dup}"
            )

        except Exception as e:
            print(f"  ❌ Error processing {fname}: {e}")
            log.error(f"process_new_transactions: error en {fname}: {e}")

    if new_rows:
        # Drop all-NA columns of the new frame (e.g. ticker) and skip empty frames
        # so pd.concat does not emit its dtype-inference FutureWarning.
        df_new_rows = pd.DataFrame(new_rows).dropna(axis=1, how='all')
        if df_ops.empty:
            extra = [c for c in df_new_rows.columns if c not in df_ops.columns]
            df_ops = df_new_rows.reindex(columns=[*df_ops.columns, *extra])
        else:
            df_ops = pd.concat([df_ops, df_new_rows], ignore_index=True)
        df_ops = df_ops.sort_values('Date', kind='mergesort')
        print(f"🟢 {len(new_rows)} new transaction(s) added.")
        log.info(f"process_new_transactions: total {len(new_rows)} transacciones nuevas añadidas")
    else:
        print("ℹ️  All transactions already existed. Nothing added.")
        log.info("process_new_transactions: sin transacciones nuevas (todo ya existía)")

    return df_ops


def save_operations(df_ops: pd.DataFrame) -> None:
    """Persist the operations DF to processing/operaciones.csv."""
    log = config.get_logger()
    os.makedirs(config.PROCESSING_DIR, exist_ok=True)
    with config.DATA_LOCK:
        _backup_file(config.OPERATIONS_FILE)
    df_export = df_ops.loc[:, ~df_ops.columns.duplicated()].copy()
    df_export['eur'] = 'EUR'
    cols = [c for c in config.OPERATIONS_COLS if c in df_export.columns]
    with config.DATA_LOCK:
        config.atomic_to_csv(df_export[cols], config.OPERATIONS_FILE, index=False)
    log.info(f"save_operations: {len(df_export)} filas guardadas → {config.OPERATIONS_FILE}")
    print(f"💾 Operations saved → {config.OPERATIONS_FILE}")


# ─────────────────────────────────────────────────────────────────────────
# Custom stock sources  (defined in sources.json → stock_sources)
# ─────────────────────────────────────────────────────────────────────────

def merge_custom_stock_sources(df_ops: pd.DataFrame) -> pd.DataFrame:
    """
    For each enabled stock_source in sources.json, look for matching files
    in input/, parse them according to column_map + defaults, and append
    the resulting rows to df_ops (in-memory only, not persisted).
    """
    sources = config.get_stock_sources()
    if not sources:
        return df_ops

    input_dir = config.INPUT_DIR
    if not os.path.exists(input_dir):
        return df_ops

    for src in sources:
        pattern = src.get("file_pattern", "")
        col_map = src.get("column_map", {})
        defaults = src.get("defaults", {})
        name = src.get("name", pattern)

        matched_files = [
            f for f in os.listdir(input_dir)
            if fnmatch.fnmatch(f.lower(), pattern.lower())
        ]
        if not matched_files:
            continue

        for fname in matched_files:
            filepath = os.path.join(input_dir, fname)
            try:
                df_src = pd.read_csv(filepath)

                # Build normalised DataFrame using column_map
                ops: dict[str, object] = {}
                for target_col, source_col in col_map.items():
                    if source_col in df_src.columns:
                        ops[target_col] = df_src[source_col]

                if 'Date' not in ops:
                    print(f"  ⚠️ Source '{name}': no Date mapping – skipping {fname}")
                    continue

                df_mapped = pd.DataFrame(ops)

                # Apply defaults for missing columns
                for col, val in defaults.items():
                    if col not in df_mapped.columns:
                        df_mapped[col] = val

                # Ensure standard columns
                # Custom sources use ISO format (YYYY-MM-DD); dayfirst=True would swap
                # month and day for ambiguous dates like "2023-07-06" → "2023-06-07".
                df_mapped['Date'] = pd.to_datetime(df_mapped['Date'], dayfirst=False, errors='coerce')
                for col in ['Quantity', 'Price', 'Value']:
                    if col in df_mapped.columns:
                        df_mapped[col] = pd.to_numeric(df_mapped[col], errors='coerce')
                if 'eur' not in df_mapped.columns:
                    df_mapped['eur'] = 'EUR'

                # Drop rows with bad dates or zero/negative quantity
                df_mapped = df_mapped.dropna(subset=['Date'])
                if 'Quantity' in df_mapped.columns:
                    df_mapped = df_mapped[df_mapped['Quantity'] > 0]

                # If compute_value_from_price is set, derive Value = Price × Quantity
                # so that invested capital is distributed correctly across vest dates.
                if src.get("compute_value_from_price", False):
                    if 'Price' in df_mapped.columns and 'Quantity' in df_mapped.columns:
                        df_mapped['Value'] = (df_mapped['Price'] * df_mapped['Quantity']).fillna(0.0)

                # Validate required columns before concat
                schemas.validate_dataframe(df_mapped, source_name=name)

                n = len(df_mapped)
                df_ops = pd.concat([df_ops, df_mapped], ignore_index=True)
                print(f"  🟢 {n} rows merged from '{name}' ({fname})")

            except Exception as e:
                print(f"  ❌ Error loading '{name}' from {fname}: {e}")

    df_ops = df_ops.sort_values('Date', kind='mergesort').reset_index(drop=True)
    return df_ops


# ─────────────────────────────────────────────────────────────────────────
# Crypto operations  (processing/crypto.csv)
# ─────────────────────────────────────────────────────────────────────────

def load_crypto_operations() -> pd.DataFrame:
    """Load normalised crypto operations, with fallback to raw exports."""
    cols = ['Date', 'Product', 'Coin', 'Quantity', 'ticker']
    if not os.path.exists(config.CRYPTO_DB):
        # Fallback: if crypto.csv does not exist yet, try parsing raw exchange
        # exports located in processing/ (and input/ if present).
        sources = config.get_crypto_sources()
        if not sources:
            return pd.DataFrame(columns=cols)

        per_file: list[list[dict]] = []
        for src in sources:
            pattern = src.get("file_pattern", "")
            for base_dir in [config.PROCESSING_DIR, config.INPUT_DIR]:
                if not os.path.exists(base_dir):
                    continue
                matched = [
                    f for f in os.listdir(base_dir)
                    if fnmatch.fnmatch(f.lower(), pattern.lower())
                ]
                for fname in matched:
                    filepath = os.path.join(base_dir, fname)
                    try:
                        df_raw = pd.read_csv(filepath)
                    except Exception:
                        continue
                    parsed = _parse_crypto_rows(df_raw, src)
                    if parsed:
                        per_file.append(parsed)

        # Overlapping copies (input/ + processing/) are merged, but identical
        # fills inside one export are kept.
        rows = _merge_crypto_files(per_file)
        if not rows:
            return pd.DataFrame(columns=cols)

        df = pd.DataFrame(rows)
        df['Date'] = pd.to_datetime(df['Date'], errors='coerce')
        return df.sort_values('Date').reset_index(drop=True)

    df = pd.read_csv(config.CRYPTO_DB)
    df.columns = [c.strip() for c in df.columns]
    df['Date'] = pd.to_datetime(df['Date'], errors='coerce')
    return df.sort_values('Date')


def save_crypto_operations(df_crypto: pd.DataFrame) -> None:
    """Persist crypto operations DF to processing/crypto.csv with backup."""
    log = config.get_logger()
    os.makedirs(config.PROCESSING_DIR, exist_ok=True)
    _backup_file(config.CRYPTO_DB)

    cols = ['Date', 'Product', 'Coin', 'Quantity', 'ticker']
    df_export = df_crypto.loc[:, ~df_crypto.columns.duplicated()].copy()
    for col in cols:
        if col not in df_export.columns:
            df_export[col] = None

    df_export = df_export[cols].sort_values('Date', kind='mergesort')
    with config.DATA_LOCK:
        config.atomic_to_csv(df_export, config.CRYPTO_DB, index=False)
    log.info(f"save_crypto_operations: {len(df_export)} filas guardadas → {config.CRYPTO_DB}")
    print(f"💾 Crypto operations saved → {config.CRYPTO_DB}")


def crypto_fingerprint(date, coin, quantity, ticker) -> str:
    """Stable content hash of a crypto row (Date+Coin+Quantity+ticker).

    Unlike the positional `id`, it survives re-sorting / other rows being
    added or removed, so PUT/DELETE can detect that the row they target moved.
    """
    ts = pd.to_datetime(date, errors="coerce")
    d = ts.strftime("%Y-%m-%d %H:%M:%S") if pd.notna(ts) else str(date)
    try:
        q = f"{float(quantity):.10g}"
    except (TypeError, ValueError):
        q = str(quantity)
    raw = f"{d}|{str(coin).strip().upper()}|{q}|{str(ticker or '').strip()}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def crypto_dedup_key(date, coin, quantity) -> str:
    ts = pd.to_datetime(date, errors="coerce")
    d = ts.strftime("%Y-%m-%d %H:%M:%S") if pd.notna(ts) else str(date)
    try:
        q = f"{float(quantity):.10g}"
    except (TypeError, ValueError):
        q = str(quantity)
    return f"{d}|{str(coin).strip().upper()}|{q}"


def _crypto_key_counts(df: pd.DataFrame) -> Counter:
    """Multiset of crypto_dedup_key over a DataFrame (Date, Coin, Quantity)."""
    if df is None or len(df) == 0:
        return Counter()
    return Counter(
        crypto_dedup_key(d, c, q)
        for d, c, q in zip(df['Date'], df['Coin'], df['Quantity'])
    )


def _merge_crypto_files(per_file_rows: list[list[dict]]) -> list[dict]:
    """Union of rows from several exports, tolerant to overlapping files.

    Within one file every row counts (identical fills are real). Across files
    a key appears max(count per file) times, so the same export present in
    both input/ and processing/ (or two overlapping date ranges) is not added
    twice.
    """
    taken: Counter = Counter()
    out: list[dict] = []
    for rows in per_file_rows:
        seen_here: Counter = Counter()
        for r in rows:
            key = crypto_dedup_key(r['Date'], r['Coin'], r['Quantity'])
            seen_here[key] += 1
            if seen_here[key] > taken[key]:
                taken[key] += 1
                out.append(r)
    return out


def _filter_new_crypto_rows(rows: list[dict], existing: Counter, tomb: set[str]):
    """Split parsed rows into (new, n_duplicates) with MULTISET semantics.

    Exchanges emit several identical fills in the same second (same coin and
    amount). A plain set would collapse them into one; here each existing
    occurrence absorbs exactly one incoming row, so N identical fills in the
    export yield N rows. Tombstoned keys (rows deleted/edited by hand) are
    always skipped.
    """
    remaining = Counter(existing)
    new, n_dup = [], 0
    for r in rows:
        key = crypto_dedup_key(r['Date'], r['Coin'], r['Quantity'])
        if key in tomb:
            n_dup += 1
        elif remaining[key] > 0:
            remaining[key] -= 1
            n_dup += 1
        else:
            new.append(r)
    return new, n_dup


def _tombstone_file() -> str:
    return os.path.join(config.PROCESSING_DIR, "crypto_deleted.json")


def load_crypto_tombstones() -> set[str]:
    """Keys (Date|Coin|Quantity) of exchange rows the user deleted/edited by hand.
    process_crypto_transactions skips them so they are not resurrected from the
    permanent exchange export on the next ingestion."""
    path = _tombstone_file()
    if not os.path.exists(path):
        return set()
    try:
        with open(path, "r", encoding="utf-8") as f:
            return set(map(str, json.load(f)))
    except Exception as e:
        config.get_logger().warning(f"crypto_deleted.json ilegible: {e}")
        return set()


def update_crypto_tombstones(add=(), remove=()) -> None:
    with config.DATA_LOCK:
        cur = load_crypto_tombstones()
        new = (cur | set(add)) - set(remove)
        if new != cur:
            config.atomic_write_json(_tombstone_file(), sorted(new), indent=2)


def _parse_crypto_rows(df_raw: pd.DataFrame, src: dict) -> list[dict]:
    """Parse a raw crypto export dataframe into normalised (signed) rows.

    Sign rules when the export has an Operation column:
      * ``buy_operations``  -> only their POSITIVE amounts are kept (inflows).
      * ``sell_operations`` -> only their NEGATIVE amounts are kept (sells,
        conversions to another coin, withdrawals). They are stored with a
        negative Quantity, which ``core.calculate_crypto_portfolio`` treats as
        an outflow (balance and net capital go down).
      An operation may appear in both lists (e.g. "Binance Convert").
    Without an Operation column (or with no lists configured) every non-zero
    signed amount is kept as is.

    ``exclude_coins`` drops fiat / stablecoin legs (EUR, USDT...) that are only
    the funding side of a buy or the proceeds side of a sell.
    """
    col_map      = src.get("column_map", {})
    coins_filter = set(c.upper() for c in src.get("coins", []))
    enforce_coins_filter = bool(src.get("enforce_coins_filter", False))
    exclude_coins = set(str(c).upper() for c in src.get("exclude_coins", []))
    buy_ops      = set(src.get("buy_operations", []))
    sell_ops     = set(src.get("sell_operations", []))

    date_col = col_map.get("Date", "UTC_Time")
    coin_col = col_map.get("Coin", "Coin")
    qty_col  = col_map.get("Quantity", "Change")
    op_col   = col_map.get("Operation", "Operation")

    out: list[dict] = []
    for _, row in df_raw.iterrows():
        coin = str(row.get(coin_col, '')).strip().upper()
        qty_raw = pd.to_numeric(row.get(qty_col), errors='coerce')
        if pd.isna(qty_raw):
            continue
        change = float(qty_raw)

        if change == 0 or not coin:
            continue

        # Coin filters
        if coin in exclude_coins:
            continue
        if enforce_coins_filter and coins_filter and coin not in coins_filter:
            continue

        # Operation + sign filter (if the export has an Operation column)
        if op_col in df_raw.columns and (buy_ops or sell_ops):
            op = str(row.get(op_col, '')).strip()
            is_inflow = change > 0 and op in buy_ops
            is_outflow = change < 0 and op in sell_ops
            if not (is_inflow or is_outflow):
                continue

        dt = pd.to_datetime(row.get(date_col), errors='coerce')
        if pd.isna(dt):
            continue

        out.append({
            'Date':     dt,
            'Product':  coin,
            'Coin':     coin,
            'Quantity': change,
            'ticker':   f"{coin}-EUR",
        })

    return out


def preview_new_crypto_transactions() -> list[dict]:
    """Detect new crypto transactions in input/ WITHOUT saving or deleting.
    Only pending files in input/ are reported (processing/ files are permanent
    sources, not part of the confirm-before-save flow)."""
    sources = config.get_crypto_sources()
    result: list[dict] = []
    if not sources or not os.path.exists(config.INPUT_DIR):
        return result

    df_current = load_crypto_operations()
    tomb = load_crypto_tombstones()
    existing = _crypto_key_counts(df_current)

    for src in sources:
        pattern = src.get("file_pattern", "")
        name    = src.get("name", pattern)
        matched = [
            f for f in os.listdir(config.INPUT_DIR)
            if fnmatch.fnmatch(f.lower(), pattern.lower())
        ]
        for fname in matched:
            filepath = os.path.join(config.INPUT_DIR, fname)
            try:
                df_raw = pd.read_csv(filepath)
                file_rows = _parse_crypto_rows(df_raw, src)
                fresh, n_dup = _filter_new_crypto_rows(file_rows, existing, tomb)
                entries = []
                for r in fresh:
                    entries.append({
                        "date": (r['Date'].strftime('%Y-%m-%d')
                                 if pd.notna(r['Date']) else str(r['Date'])),
                        "coin": str(r['Coin']),
                        "quantity": round(float(r['Quantity']), 8),
                        "ticker": str(r['ticker']),
                    })
                result.append({
                    "file": fname, "kind": "crypto", "source": name,
                    "rows_read": len(file_rows), "new": len(entries), "duplicates": n_dup,
                    "entries": entries,
                })
            except Exception as e:
                config.get_logger().error(f"preview_new_crypto_transactions: {fname}: {e}")
                result.append({"file": fname, "kind": "crypto", "source": name,
                               "error": "No se pudo leer el archivo (ver ingesta.log).", "entries": []})
    return result


def process_crypto_transactions() -> pd.DataFrame:
    """
    For each enabled crypto_source in sources.json, scan input/ for
    matching CSV files, parse them according to the source config,
    deduplicate against the existing crypto DB, and persist.

    Returns the updated crypto DF.
    """
    sources = config.get_crypto_sources()
    df_current = load_crypto_operations()

    if not sources:
        return df_current

    input_dir = config.INPUT_DIR
    processing_dir = config.PROCESSING_DIR
    if not os.path.exists(input_dir) and not os.path.exists(processing_dir):
        return df_current

    log = config.get_logger()
    per_file: list[list[dict]] = []

    for src in sources:
        pattern        = src.get("file_pattern", "")
        name           = src.get("name", pattern)

        matched_sources: list[tuple[str, str, bool]] = []
        if os.path.exists(input_dir):
            matched_sources.extend([
                (f, os.path.join(input_dir, f), True)
                for f in os.listdir(input_dir)
                if fnmatch.fnmatch(f.lower(), pattern.lower())
            ])
        if os.path.exists(processing_dir):
            matched_sources.extend([
                (f, os.path.join(processing_dir, f), False)
                for f in os.listdir(processing_dir)
                if fnmatch.fnmatch(f.lower(), pattern.lower())
            ])

        if not matched_sources:
            continue

        print(f"📥 Processing '{name}': {len(matched_sources)} file(s)...")

        for fname, filepath, from_input in matched_sources:
            try:
                df_raw = pd.read_csv(filepath)
                file_rows = _parse_crypto_rows(df_raw, src)

                per_file.append(file_rows)
                if from_input:
                    os.remove(filepath)
                    print(f"  ✅ Processed & deleted: {fname}")
                else:
                    print(f"  ✅ Processed: {fname}")
                log.info(
                    f"process_crypto_transactions: archivo={fname} fuente='{name}' "
                    f"filas_válidas={len(file_rows)} origen={'input' if from_input else 'processing'}"
                )

            except Exception as e:
                print(f"  ❌ Error with {fname}: {e}")
                log.error(f"process_crypto_transactions: error en {fname}: {e}")

    new_rows = _merge_crypto_files(per_file)
    if not new_rows:
        print("ℹ️  No new crypto transactions found.")
        return df_current

    # Dedup against existing rows (multiset) + tombstones
    tomb = load_crypto_tombstones()
    fresh, n_dup = _filter_new_crypto_rows(new_rows, _crypto_key_counts(df_current), tomb)
    if n_dup > 0:
        print(f"ℹ️  {n_dup} duplicate(s)/deleted row(s) skipped.")
    if not fresh:
        print("ℹ️  No new crypto transactions found.")
        return df_current

    df_new = pd.DataFrame(fresh)
    if len(df_current) > 0:
        df_updated = pd.concat([df_current, df_new], ignore_index=True)
    else:
        df_updated = df_new

    df_updated['_sort'] = pd.to_datetime(df_updated['Date'], errors='coerce')
    df_updated = (df_updated.sort_values('_sort', kind='stable')
                  .drop(columns=['_sort']).reset_index(drop=True))
    save_crypto_operations(df_updated)
    log.info(
        f"process_crypto_transactions: {len(df_updated)} filas totales guardadas "
        f"(nuevas={len(fresh)} duplicadas={n_dup}) → {config.CRYPTO_DB}"
    )
    return df_updated

import csv
import os
import re
import shutil
import sys
import threading
import time
import traceback
from datetime import datetime
from pathlib import Path

import requests

try:
    import pyperclip
    from pynput import keyboard, mouse
    QUEUE_AVAILABLE = True
except ImportError:
    QUEUE_AVAILABLE = False

try:
    import winsound
except ImportError:
    winsound = None

SPANSH_URL = "https://spansh.co.uk/api/systems/field_values/system_names"

# Stellar Forge heuristics for ranking unmatched stars
FORGE_CUTOFF_YEAR = 2014
BRIGHT_VMAG_CUTOFF = 10.5
MODERATE_VMAG_CUTOFF = 12.0

# Macro timing (bump slightly if Elite's UI drops a paste or backspace)
AUTO_SEARCH_MACRO = True
KEY_DELAY_SEC = 0.06
BACKSPACE_DELAY_SEC = 0.015

# Catalog prefixes to ignore in both Spansh lookups and Galaxy Map searches
SKIPPED_ALIAS_PREFIXES = ("UCAC",)

# Checked in order of highest hit-rate in Elite Dangerous
ALIAS_COLUMNS = [
    "HIP_Name",
    "HD_Name",
    "HR_Name",
    "NGC_Name",
    "V_Name",
    "TYC_Name",
    "BD_Name",
    "CD_Name",
    "CPD_Name",
    "2MASS_Name",
    "Main_Name",
]

TOP_CATALOG_COLUMNS = {"HIP_Name", "HD_Name", "HR_Name", "V_Name"}
NON_2MASS_CATALOG_COLUMNS = {
    "HIP_Name", "HD_Name", "HR_Name", "NGC_Name", "V_Name",
    "TYC_Name", "BD_Name", "CD_Name", "CPD_Name",
}

# Strips SIMBAD-only prefixes like "*Cl* ", "Cl* ", "Cl ", "V* ", "* ", "** ", "EM* ", "NAME "
SIMBAD_PREFIX_RE = re.compile(
    r"^(?:(?:\*?Cl\*\s*|\*?Cl\s+|\*?V\*\s*|[A-Za-z]{2,4}\*\s+|\*+\s+|NAME\s+))+",
    flags=re.IGNORECASE,
)

# All 88 IAU constellation abbreviations mapped to Elite's Latin genitive spelling
CONSTELLATIONS = {
    "and": "Andromedae", "ant": "Antliae", "aps": "Apodis", "aqr": "Aquarii",
    "aql": "Aquilae", "ara": "Arae", "ari": "Arietis", "aur": "Aurigae",
    "boo": "Bootis", "cae": "Caeli", "cam": "Camelopardalis", "cnc": "Cancri",
    "cvn": "Canum Venaticorum", "cma": "Canis Majoris", "cmi": "Canis Minoris",
    "cap": "Capricorni", "car": "Carinae", "cas": "Cassiopeiae", "cen": "Centauri",
    "cep": "Cephei", "cet": "Ceti", "cha": "Chamaeleontis", "cir": "Circini",
    "col": "Columbae", "com": "Comae Berenices", "cra": "Coronae Australis",
    "crb": "Coronae Borealis", "crv": "Corvi", "crt": "Crateris", "cru": "Crucis",
    "cyg": "Cygni", "del": "Delphini", "dor": "Doradus", "dra": "Draconis",
    "equ": "Equulei", "eri": "Eridani", "for": "Fornacis", "gem": "Geminorum",
    "gru": "Gruis", "her": "Herculis", "hor": "Horologii", "hya": "Hydrae",
    "hyi": "Hydri", "ind": "Indi", "lac": "Lacertae", "leo": "Leonis",
    "lmi": "Leonis Minoris", "lep": "Leporis", "lib": "Librae", "lup": "Lupi",
    "lyn": "Lyncis", "lyr": "Lyrae", "men": "Mensae", "mic": "Microscopii",
    "mon": "Monocerotis", "mus": "Muscae", "nor": "Normae", "oct": "Octantis",
    "oph": "Ophiuchi", "ori": "Orionis", "pav": "Pavonis", "peg": "Pegasi",
    "per": "Persei", "phe": "Phoenicis", "pic": "Pictoris", "psc": "Piscium",
    "psa": "Piscis Austrini", "pup": "Puppis", "pyx": "Pyxidis", "ret": "Reticuli",
    "sge": "Sagittae", "sgr": "Sagittarii", "sco": "Scorpii", "scl": "Sculptoris",
    "sct": "Scuti", "ser": "Serpentis", "sex": "Sextantis", "tau": "Tauri",
    "tel": "Telescopii", "tri": "Trianguli", "tra": "Trianguli Australis",
    "tuc": "Tucanae", "uma": "Ursae Majoris", "umi": "Ursae Minoris",
    "vel": "Velorum", "vir": "Virginis", "vol": "Volantis", "vul": "Vulpeculae",
}

REQUEST_DELAY_SEC = 0.25


def beep(freq: int = 880, duration_ms: int = 65) -> None:
    if winsound:
        try:
            winsound.Beep(freq, duration_ms)
        except RuntimeError:
            pass


def enable_windows_vt_mode() -> None:
    """Enable ANSI/VT escape sequences on Windows consoles."""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        mode = ctypes.c_uint32()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            kernel32.SetConsoleMode(handle, mode.value | 0x0004)
    except Exception:
        pass


def set_window_title(title: str) -> None:
    """Update the terminal window and taskbar title."""
    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.kernel32.SetConsoleTitleW(title)
            return
        except Exception:
            pass
    try:
        sys.stdout.write(f"\x1b]0;{title}\x07")
        sys.stdout.flush()
    except Exception:
        pass


def supports_osc_progress() -> bool:
    """Detect terminals that support OSC 9;4 taskbar/tab progress bars."""
    if os.environ.get("WT_SESSION") or os.environ.get("ConEmuPID"):
        return True
    term_prog = os.environ.get("TERM_PROGRAM", "").lower()
    return term_prog in {"iterm.app", "wezterm", "ghostty"}


def format_eta(seconds: float | None) -> str:
    if seconds is None or seconds < 0:
        return "--:--"
    total_sec = int(round(seconds))
    mins, secs = divmod(total_sec, 60)
    hrs, mins = divmod(mins, 60)
    if hrs > 0:
        return f"{hrs}h {mins:02d}m"
    return f"{mins}m {secs:02d}s"


class SpanshProgressTracker:
    """Drives an inline terminal bar, taskbar title ETA, and native taskbar progress fill."""

    def __init__(self, total: int, label: str) -> None:
        self.total = max(total, 0)
        self.label = label
        self.current = 0
        self.hits = 0
        self.start_time = time.monotonic()
        self.active = True
        self.last_bar_len = 0
        self.use_osc_bar = supports_osc_progress()

        enc = sys.stdout.encoding or "utf-8"
        try:
            "█░".encode(enc)
            self.fill_char, self.empty_char = "█", "░"
        except (UnicodeEncodeError, LookupError):
            self.fill_char, self.empty_char = "#", "-"

        enable_windows_vt_mode()

    def _set_taskbar_progress(self, state: int, percent: int) -> None:
        """Emit OSC 9;4 (state: 0=clear, 1=normal green, 2=error red)."""
        if not self.use_osc_bar:
            return
        pct = max(0, min(100, int(percent)))
        try:
            sys.stdout.write(f"\x1b]9;4;{state};{pct}\x07")
            sys.stdout.flush()
        except Exception:
            pass

    def _build_bar_text(self) -> tuple[str, int, str]:
        if self.total == 0:
            pct_float = 100.0
            eta_str = "0m 00s"
        else:
            pct_float = (self.current / self.total) * 100.0
            if self.current > 0:
                elapsed = time.monotonic() - self.start_time
                remaining = (elapsed / self.current) * (self.total - self.current)
                eta_str = format_eta(remaining)
            else:
                eta_str = "--:--"

        pct_int = int(round(pct_float))
        bar_width = 24
        filled = int(round((pct_float / 100.0) * bar_width))
        filled = max(0, min(bar_width, filled))
        bar = (self.fill_char * filled) + (self.empty_char * (bar_width - filled))

        text = (
            f"[{bar}] {pct_float:5.1f}% "
            f"({self.current}/{self.total}) | Hits: {self.hits} | ETA: {eta_str}"
        )

        cols = shutil.get_terminal_size((100, 24)).columns
        if len(text) >= cols:
            text = text[: max(10, cols - 1)]

        return text, pct_int, eta_str

    def _clear_bar_line(self) -> None:
        if self.last_bar_len > 0:
            sys.stdout.write("\r" + (" " * self.last_bar_len) + "\r")
            sys.stdout.flush()
            self.last_bar_len = 0

    def _render(self) -> None:
        text, pct_int, eta_str = self._build_bar_text()
        pad = max(0, self.last_bar_len - len(text))
        sys.stdout.write("\r" + text + (" " * pad))
        sys.stdout.flush()
        self.last_bar_len = len(text)

        set_window_title(
            f"{pct_int}% ({self.current}/{self.total}) | {self.hits} hits | ETA {eta_str} - {self.label}"
        )
        self._set_taskbar_progress(1, pct_int)

    def start(self) -> None:
        self._render()

    def log(self, message: str) -> None:
        """Print a normal scrolling log line cleanly above the pinned progress bar."""
        self._clear_bar_line()
        print(message)
        if self.active:
            self._render()

    def log_and_update(self, message: str, current: int, hits: int) -> None:
        """Print a star result and advance the progress bar in one smooth step."""
        self._clear_bar_line()
        print(message)
        self.current = current
        self.hits = hits
        if self.active:
            self._render()

    def finish(self, completed: bool = True) -> None:
        if not self.active:
            return
        self.active = False
        if completed:
            self._render()
            sys.stdout.write("\n")
            sys.stdout.flush()
            self.last_bar_len = 0
            set_window_title(f"DONE ({self.hits} hits / {self.total} stars) - {self.label}")
            self._set_taskbar_progress(0, 0)
            beep(659, 80)
            beep(784, 80)
            beep(1046, 130)
        else:
            self._clear_bar_line()
            set_window_title(f"STOPPED ({self.current}/{self.total}) - {self.label}")
            self._set_taskbar_progress(0, 0)


def normalize_star_name(raw: str) -> str:
    """Collapse SIMBAD padding spaces and match Elite's catalog formatting."""
    if not raw:
        return ""
    cleaned = raw.strip().strip('"').strip("'").strip()
    if not cleaned or cleaned.lower() in {"null", "none", "nan", "--", "-"}:
        return ""
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    cleaned = re.sub(r"^(BD|CD|CPD)\s+([+-])", r"\1\2", cleaned, flags=re.IGNORECASE)
    return cleaned


def clean_alias_for_elite(raw: str) -> str:
    """Normalize a SIMBAD identifier and strip SIMBAD-only object prefixes."""
    normalized = normalize_star_name(raw)
    if not normalized:
        return ""
    stripped = SIMBAD_PREFIX_RE.sub("", normalized).strip()
    stripped = re.sub(r"^(BD|CD|CPD)\s+([+-])", r"\1\2", stripped, flags=re.IGNORECASE)
    return stripped


def is_skipped_alias(name: str) -> bool:
    """Return True if the cleaned alias starts with an ignored catalog prefix (e.g. UCAC)."""
    cleaned = clean_alias_for_elite(name).upper()
    if not cleaned:
        return True
    return cleaned.startswith(tuple(p.upper() for p in SKIPPED_ALIAS_PREFIXES))


def parse_float(raw: str) -> float | None:
    if not raw:
        return None
    cleaned = raw.strip().strip('"').strip("'").strip()
    if not cleaned or cleaned.lower() in {"null", "none", "nan", "--", "-"}:
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


def extract_bib_year(raw: str) -> int | None:
    if not raw:
        return None
    cleaned = raw.strip().strip('"').strip("'").strip()
    match = re.match(r"^(\d{4})", cleaned)
    if not match:
        return None
    year = int(match.group(1))
    return year if 1800 <= year <= 2100 else None


def earliest_year(a: int | None, b: int | None) -> int | None:
    if a is None:
        return b
    if b is None:
        return a
    return min(a, b)


def expand_constellation(name: str) -> list[str]:
    """Expand trailing IAU 3-letter constellation codes (e.g. 'V948 Sco' -> 'V948 Scorpii')."""
    parts = name.split()
    if len(parts) < 2:
        return []

    expanded = []

    last_genitive = CONSTELLATIONS.get(parts[-1].lower())
    if last_genitive:
        expanded.append(" ".join(parts[:-1] + [last_genitive]))

    if len(parts) >= 3 and re.fullmatch(r"[A-Za-z]", parts[-1]):
        prev_genitive = CONSTELLATIONS.get(parts[-2].lower())
        if prev_genitive:
            expanded.append(" ".join(parts[:-2] + [prev_genitive]))

    return expanded


def detect_delimiter(file_path: Path) -> str:
    with file_path.open("r", encoding="utf-8-sig", newline="") as f:
        sample = f.read(4096)
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",\t;|")
        return dialect.delimiter
    except csv.Error:
        return "\t" if "\t" in sample else ","


def is_existing_report(file_path: Path) -> bool:
    """Check whether the input file is an already-generated _spansh_matches.txt report."""
    if file_path.suffix.lower() != ".txt":
        return False
    try:
        text = file_path.read_text(encoding="utf-8-sig")
    except OSError:
        return False
    return "SECTION 2: UNMATCHED STARS" in text


def load_unmatched_from_report(file_path: Path) -> list[dict]:
    """Read Section 2 unmatched candidates directly from a previous .txt report."""
    lines = file_path.read_text(encoding="utf-8-sig").splitlines()
    header_idx = None

    for idx, line in enumerate(lines):
        if line.startswith("Tier") and "Try in Galaxy Map" in line:
            header_idx = idx
            break

    if header_idx is None:
        return []

    header = lines[header_idx]
    sp_start = header.index("Spectral")
    bib_start = header.index("Earliest Bibcodes")
    main_start = header.index("SIMBAD Main")
    try_start = header.index("Try in Galaxy Map")

    unmatched = []
    for line in lines[header_idx + 2:]:
        if not line.strip():
            continue
        tier = line[:6].strip().upper()
        if tier not in {"HIGH", "MED", "LOW"}:
            continue

        v_mag = parse_float(line[6:14].strip())
        prob_raw = line[14:sp_start].strip().rstrip("%")
        membership = parse_float(prob_raw)
        sp_type = line[sp_start:bib_start].strip()
        if sp_type == "-":
            sp_type = ""
        bib_summary = line[bib_start:main_start].strip()
        main_name = line[main_start:try_start].strip()
        try_str = line[try_start:].strip()

        aliases = []
        seen = set()
        for raw_a in try_str.split("|"):
            cleaned = clean_alias_for_elite(raw_a)
            if not cleaned or is_skipped_alias(cleaned):
                continue
            expanded = expand_constellation(cleaned)
            for candidate in (expanded if expanded else [cleaned]):
                if candidate.lower() not in seen:
                    seen.add(candidate.lower())
                    aliases.append(candidate)

        if not aliases:
            cleaned_main = clean_alias_for_elite(main_name)
            if cleaned_main and not is_skipped_alias(cleaned_main):
                expanded = expand_constellation(cleaned_main)
                aliases = expanded if expanded else [cleaned_main]

        if not aliases:
            continue

        unmatched.append({
            "tier": tier,
            "v_mag": v_mag,
            "membership": membership,
            "spectral_type": sp_type,
            "bib_summary": bib_summary,
            "main_name": main_name,
            "manual_aliases": aliases,
        })

    return unmatched


def load_simbad_export(file_path: Path) -> list[dict]:
    """Load SIMBAD rows and merge duplicates sharing the same Main_Name."""
    delimiter = detect_delimiter(file_path)
    merged: dict[str, dict] = {}
    order: list[str] = []

    with file_path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f, delimiter=delimiter)
        if not reader.fieldnames:
            raise ValueError("Could not find any column headers in the input file.")

        col_lookup = {name.strip().lower(): name for name in reader.fieldnames}

        main_key = col_lookup.get("main_name")
        sp_key = col_lookup.get("spectral_type") or col_lookup.get("sp_type")
        mem_key = col_lookup.get("membership") or col_lookup.get("membership_probability")
        vmag_key = col_lookup.get("v_mag") or col_lookup.get("v")
        plx_bib_key = col_lookup.get("first_plx_bibcode")
        dist_bib_key = col_lookup.get("first_dist_bibcode")
        spt_bib_key = col_lookup.get("first_spt_bibcode")

        for row in reader:
            row_aliases: list[str] = []
            row_manual: list[str] = []
            row_cats: set[str] = set()

            for col in ALIAS_COLUMNS:
                actual_key = col_lookup.get(col.lower())
                if not actual_key:
                    continue
                cleaned = clean_alias_for_elite(row.get(actual_key, ""))
                if not cleaned or is_skipped_alias(cleaned):
                    continue

                row_cats.add(col)

                expanded = expand_constellation(cleaned)
                for full_name in expanded:
                    if not is_skipped_alias(full_name):
                        row_aliases.append(full_name)
                        row_manual.append(full_name)

                row_aliases.append(cleaned)
                if not expanded:
                    row_manual.append(cleaned)

            if not row_aliases:
                continue

            main_name = normalize_star_name(row.get(main_key, "")) if main_key else row_aliases[0]
            if not main_name:
                main_name = row_aliases[0]

            star_key = main_name.lower()
            sp_type = (row.get(sp_key, "") or "").strip() if sp_key else ""
            mem_val = parse_float(row.get(mem_key, "")) if mem_key else None
            v_mag = parse_float(row.get(vmag_key, "")) if vmag_key else None
            plx_year = extract_bib_year(row.get(plx_bib_key, "")) if plx_bib_key else None
            dist_year = extract_bib_year(row.get(dist_bib_key, "")) if dist_bib_key else None
            spt_year = extract_bib_year(row.get(spt_bib_key, "")) if spt_bib_key else None

            if star_key not in merged:
                merged[star_key] = {
                    "main_name": main_name,
                    "spectral_type": sp_type,
                    "membership": mem_val,
                    "v_mag": v_mag,
                    "plx_year": plx_year,
                    "dist_year": dist_year,
                    "spt_year": spt_year,
                    "catalogs": set(row_cats),
                    "aliases": [],
                    "_alias_seen": set(),
                    "manual_aliases": [],
                    "_manual_seen": set(),
                }
                order.append(star_key)

            entry = merged[star_key]
            if sp_type and not entry["spectral_type"]:
                entry["spectral_type"] = sp_type
            if mem_val is not None and (entry["membership"] is None or mem_val > entry["membership"]):
                entry["membership"] = mem_val
            if v_mag is not None and entry["v_mag"] is None:
                entry["v_mag"] = v_mag
            entry["plx_year"] = earliest_year(entry["plx_year"], plx_year)
            entry["dist_year"] = earliest_year(entry["dist_year"], dist_year)
            entry["spt_year"] = earliest_year(entry["spt_year"], spt_year)
            entry["catalogs"].update(row_cats)

            for a in row_aliases:
                if a.lower() not in entry["_alias_seen"]:
                    entry["_alias_seen"].add(a.lower())
                    entry["aliases"].append(a)

            for m in row_manual:
                if m.lower() not in entry["_manual_seen"]:
                    entry["_manual_seen"].add(m.lower())
                    entry["manual_aliases"].append(m)

    stars = []
    for key in order:
        item = merged[key]
        item.pop("_alias_seen", None)
        item.pop("_manual_seen", None)
        stars.append(item)
    return stars


def _is_safe_word_completion(candidate_lower: str, target_lower: str) -> bool:
    """Allow partial matches that only complete a trailing word with letters (e.g. 'v948 sco' -> 'v948 scorpii')."""
    if not re.search(r"[a-z]{2,}$", target_lower):
        return False
    if not candidate_lower.startswith(target_lower):
        return False
    remainder = candidate_lower[len(target_lower):]
    return bool(remainder) and bool(re.fullmatch(r"[a-z]+", remainder))


def lookup_spansh(session: requests.Session, star_name: str, log_fn=print) -> dict | None:
    """Query Spansh for an exact match, with a safe letter-only word-completion fallback."""
    cleaned_query = clean_alias_for_elite(star_name)
    if not cleaned_query or is_skipped_alias(cleaned_query):
        return None

    target = cleaned_query.lower()

    for attempt in range(3):
        try:
            resp = session.get(SPANSH_URL, params={"q": cleaned_query}, timeout=15)
            if resp.status_code == 429:
                wait = 2 * (attempt + 1)
                log_fn(f"  [Rate limit] Pausing {wait}s...")
                time.sleep(wait)
                continue
            resp.raise_for_status()
            data = resp.json()
        except requests.RequestException as exc:
            if attempt == 2:
                log_fn(f"  [Warning] Lookup failed for '{cleaned_query}': {exc}")
                return None
            time.sleep(1.5)
            continue

        candidates = []

        min_max = data.get("min_max")
        if isinstance(min_max, list):
            for entry in min_max:
                if isinstance(entry, dict) and entry.get("name"):
                    candidates.append({
                        "spansh_name": str(entry.get("name")).strip(),
                        "id64": entry.get("id64", ""),
                        "x": entry.get("x", ""),
                        "y": entry.get("y", ""),
                        "z": entry.get("z", ""),
                    })

        values = data.get("values")
        if isinstance(values, list):
            seen_names = {c["spansh_name"].lower() for c in candidates}
            for val in values:
                if isinstance(val, str):
                    cleaned = val.strip()
                    if cleaned and cleaned.lower() not in seen_names:
                        seen_names.add(cleaned.lower())
                        candidates.append({
                            "spansh_name": cleaned,
                            "id64": "",
                            "x": "",
                            "y": "",
                            "z": "",
                        })

        for cand in candidates:
            if cand["spansh_name"].lower() == target:
                return cand

        for cand in candidates:
            if _is_safe_word_completion(cand["spansh_name"].lower(), target):
                return cand

        return None

    return None


def assess_unmatched_star(star: dict) -> dict:
    """Score an unmatched star's likelihood of existing in Elite's Stellar Forge."""
    plx_y = star["plx_year"]
    dist_y = star["dist_year"]
    spt_y = star["spt_year"]
    v_mag = star["v_mag"]
    cats = star["catalogs"]

    pre_plx = plx_y is not None and plx_y < FORGE_CUTOFF_YEAR
    pre_dist = dist_y is not None and dist_y < FORGE_CUTOFF_YEAR
    pre_spt = spt_y is not None and spt_y < FORGE_CUTOFF_YEAR
    bright = v_mag is not None and v_mag <= BRIGHT_VMAG_CUTOFF
    moderate_v = v_mag is not None and v_mag <= MODERATE_VMAG_CUTOFF

    has_top_cat = bool(cats & TOP_CATALOG_COLUMNS)
    has_non_2mass = bool(cats & NON_2MASS_CATALOG_COLUMNS)

    if pre_plx or ((pre_dist or pre_spt) and bright and has_non_2mass):
        tier, tier_rank = "HIGH", 0
    elif (
        ((pre_dist or pre_spt) and has_non_2mass)
        or (bright and has_non_2mass)
        or (has_top_cat and (moderate_v or v_mag is None))
    ):
        tier, tier_rank = "MED", 1
    else:
        tier, tier_rank = "LOW", 2

    bib_parts = []
    if plx_y is not None:
        bib_parts.append(f"PLX:{plx_y}{'*' if pre_plx else ''}")
    if dist_y is not None:
        bib_parts.append(f"Dist:{dist_y}{'*' if pre_dist else ''}")
    if spt_y is not None:
        bib_parts.append(f"SpT:{spt_y}{'*' if pre_spt else ''}")

    return {
        **star,
        "tier": tier,
        "tier_rank": tier_rank,
        "pre_plx": pre_plx,
        "bib_summary": " ".join(bib_parts) if bib_parts else "none",
    }


def format_membership(val: float | None) -> str:
    if val is None:
        return "-"
    return f"{int(val)}%" if val.is_integer() else f"{val:.1f}%"


def format_vmag(val: float | None) -> str:
    return f"{val:.2f}" if val is not None else "-"


def _write_txt_file(
    target_path: Path,
    input_name: str,
    total_stars: int,
    confirmed: list[dict],
    unmatched: list[dict],
) -> None:
    lines = [
        f"Spansh Cluster Check for {input_name}",
        f"Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"Unique SIMBAD Stars: {total_stars} | Spansh Matches: {len(confirmed)} | Unmatched: {len(unmatched)}",
        "",
        "======================================================================",
        "SECTION 1: CONFIRMED IN SPANSH (Already Visited / Logged)",
        "======================================================================",
        "",
    ]

    if not confirmed:
        lines.append("No matching systems were found in Spansh.")
    else:
        name_w = max(max(len(i["spansh_name"]) for i in confirmed), len("Elite System"))
        main_w = max(max(len(i["main_name"]) for i in confirmed), len("SIMBAD Main"))
        sp_w = max(max(len(i["spectral_type"] or "-") for i in confirmed), len("Spectral"))

        header = (
            f"{'Elite System':<{name_w}}  "
            f"{'SIMBAD Main':<{main_w}}  "
            f"{'Spectral':<{sp_w}}  "
            f"{'V_Mag':>6}  "
            f"{'Prob':>6}  "
            f"Spansh URL"
        )
        lines.append(header)
        lines.append("-" * len(header))

        for item in confirmed:
            sp = item["spectral_type"] or "-"
            vm = format_vmag(item["v_mag"])
            mem = format_membership(item["membership"])
            id64 = item.get("id64", "")
            url = f"https://spansh.co.uk/system/{id64}" if id64 else ""
            lines.append(
                f"{item['spansh_name']:<{name_w}}  "
                f"{item['main_name']:<{main_w}}  "
                f"{sp:<{sp_w}}  "
                f"{vm:>6}  "
                f"{mem:>6}  "
                f"{url}".rstrip()
            )

    lines.extend([
        "",
        "======================================================================",
        "SECTION 2: UNMATCHED STARS — MANUAL GALAXY MAP CANDIDATES",
        f"(Ranked by Stellar Forge likelihood; '*' = measurement before {FORGE_CUTOFF_YEAR})",
        "======================================================================",
        "",
    ])

    if not unmatched:
        lines.append("Every star in this export matched in Spansh!")
    else:
        high_n = sum(1 for u in unmatched if u["tier"] == "HIGH")
        med_n = sum(1 for u in unmatched if u["tier"] == "MED")
        low_n = sum(1 for u in unmatched if u["tier"] == "LOW")
        lines.append(f"Priority Breakdown -> HIGH: {high_n} | MED: {med_n} | LOW: {low_n}")
        lines.append("")

        main_w = max(max(len(u["main_name"]) for u in unmatched), len("SIMBAD Main"))
        sp_w = max(max(len(u["spectral_type"] or "-") for u in unmatched), len("Spectral"))
        bib_w = max(max(len(u["bib_summary"]) for u in unmatched), len("Earliest Bibcodes"))

        header = (
            f"{'Tier':<4}  "
            f"{'V_Mag':>6}  "
            f"{'Prob':>6}  "
            f"{'Spectral':<{sp_w}}  "
            f"{'Earliest Bibcodes':<{bib_w}}  "
            f"{'SIMBAD Main':<{main_w}}  "
            f"Try in Galaxy Map"
        )
        lines.append(header)
        lines.append("-" * len(header))

        for u in unmatched:
            sp = u["spectral_type"] or "-"
            vm = format_vmag(u["v_mag"])
            mem = format_membership(u["membership"])
            valid_aliases = [
                clean_alias_for_elite(a)
                for a in u["manual_aliases"]
                if not is_skipped_alias(a)
            ]
            try_names = " | ".join(valid_aliases) if valid_aliases else "-"
            lines.append(
                f"{u['tier']:<4}  "
                f"{vm:>6}  "
                f"{mem:>6}  "
                f"{sp:<{sp_w}}  "
                f"{u['bib_summary']:<{bib_w}}  "
                f"{u['main_name']:<{main_w}}  "
                f"{try_names}"
            )

    target_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def write_results(
    base_path: Path,
    total_stars: int,
    confirmed: list[dict],
    unmatched: list[dict],
) -> Path:
    matches_path = base_path.with_name(f"{base_path.stem}_spansh_matches.txt")

    try:
        _write_txt_file(matches_path, base_path.name, total_stars, confirmed, unmatched)
        return matches_path
    except PermissionError:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        fallback_path = base_path.with_name(f"{base_path.stem}_spansh_matches_{stamp}.txt")
        print(f"\n[Notice] '{matches_path.name}' appears to be open in another program.")
        print(f"         Saving results to '{fallback_path.name}' instead.")
        _write_txt_file(fallback_path, base_path.name, total_stars, confirmed, unmatched)
        return fallback_path


def get_manual_hits_path(base_path: Path) -> Path:
    clean_stem = re.sub(r"_spansh_matches(?:_\d{8}_\d{6})?$", "", base_path.stem)
    return base_path.with_name(f"{clean_stem}_manual_hits.txt")


class GalaxyMapSearchQueue:
    def __init__(self, stars: list[dict], hits_path: Path) -> None:
        cleaned_stars = []
        for s in stars:
            valid = []
            seen = set()
            for a in (s.get("manual_aliases") or []):
                cleaned = clean_alias_for_elite(a)
                if cleaned and not is_skipped_alias(cleaned) and cleaned.lower() not in seen:
                    seen.add(cleaned.lower())
                    valid.append(cleaned)
            if not valid and s.get("main_name"):
                cleaned_main = clean_alias_for_elite(s["main_name"])
                if cleaned_main and not is_skipped_alias(cleaned_main):
                    valid = [cleaned_main]
            if valid:
                cleaned_stars.append({**s, "manual_aliases": valid})

        self.stars = cleaned_stars
        self.hits_path = hits_path
        self.star_idx = 0
        self.alias_idx = -1
        self.found_hits: list[tuple[dict, str]] = []
        self.listener = None
        self.kb = keyboard.Controller()
        self.ms = mouse.Controller()
        self.search_box_pos: tuple[int, int] | None = None
        self.unfocus_pos: tuple[int, int] | None = None
        self.last_pasted_len: int = 0
        self._action_lock = threading.Lock()

    def _run_async(self, fn) -> None:
        """Run hotkey actions off the listener thread and ignore overlapping taps."""
        if not self._action_lock.acquire(blocking=False):
            return

        def worker() -> None:
            try:
                fn()
            finally:
                self._action_lock.release()

        threading.Thread(target=worker, daemon=True).start()

    def calibrate_unfocus_pos(self) -> None:
        pos = self.ms.position
        self.unfocus_pos = (int(pos[0]), int(pos[1]))
        print(f"[CALIBRATED] Unfocus spot locked at X={self.unfocus_pos[0]}, Y={self.unfocus_pos[1]}")
        beep(622, 60)
        beep(830, 80)

    def calibrate_search_box(self) -> None:
        pos = self.ms.position
        self.search_box_pos = (int(pos[0]), int(pos[1]))
        print(f"[CALIBRATED] Search box locked at X={self.search_box_pos[0]}, Y={self.search_box_pos[1]}")
        beep(740, 60)
        beep(988, 80)

    def _send_search_macro(self, alias: str) -> None:
        """Clear previous search via unfocus/refocus (if F5+F6 set) or Backspace taps, then paste."""
        time.sleep(0.08)

        if self.search_box_pos is not None and self.unfocus_pos is not None:
            self.ms.position = self.unfocus_pos
            time.sleep(0.04)
            self.ms.click(mouse.Button.left, 1)
            time.sleep(0.08)

            self.ms.position = self.search_box_pos
            time.sleep(0.04)
            self.ms.click(mouse.Button.left, 1)
            time.sleep(0.08)
        else:
            if self.search_box_pos is not None:
                self.ms.position = self.search_box_pos
                time.sleep(0.04)
                self.ms.click(mouse.Button.left, 1)
                time.sleep(0.08)

            self.kb.tap(keyboard.Key.end)
            time.sleep(0.02)
            clear_count = (self.last_pasted_len + 4) if self.last_pasted_len > 0 else 32
            for _ in range(clear_count):
                self.kb.tap(keyboard.Key.backspace)
                time.sleep(BACKSPACE_DELAY_SEC)
            time.sleep(KEY_DELAY_SEC)

        with self.kb.pressed(keyboard.Key.ctrl_l):
            self.kb.tap("v")
        self.last_pasted_len = len(alias)

    def _search_current(self, jumped_star: bool = False) -> None:
        if self.star_idx >= len(self.stars):
            print("\nQueue complete—you've checked every selected star!")
            set_window_title("Galaxy Map Macro - Complete")
            beep(1046, 120)
            if self.listener:
                self.listener.stop()
            return

        star = self.stars[self.star_idx]
        aliases = star["manual_aliases"]
        alias = aliases[self.alias_idx]
        pyperclip.copy(alias)

        tag = "NEW STAR" if jumped_star else "NEXT"
        vm = format_vmag(star.get("v_mag"))
        sp = star.get("spectral_type") or "?"
        tier = star.get("tier", "?")
        print(
            f"[{tag}] Star {self.star_idx + 1}/{len(self.stars)} "
            f"[{tier} | V={vm} | {sp}] Alias {self.alias_idx + 1}/{len(aliases)}: {alias}"
        )
        set_window_title(
            f"Macro {self.star_idx + 1}/{len(self.stars)} ({len(self.found_hits)} hits) - {alias}"
        )

        if AUTO_SEARCH_MACRO:
            self._send_search_macro(alias)

        if jumped_star:
            beep(660, 50)
            beep(880, 70)
        else:
            beep(880, 60)

    def _append_hit(self, star: dict, alias: str) -> None:
        is_new = not self.hits_path.exists()
        with self.hits_path.open("a", encoding="utf-8") as f:
            if is_new:
                f.write("Manual Galaxy Map Hits\n")
                f.write(f"Started: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n\n")
            vm = format_vmag(star.get("v_mag"))
            sp = star.get("spectral_type") or "-"
            tier = star.get("tier", "-")
            bib = star.get("bib_summary", "-")
            f.write(
                f"{alias}  (SIMBAD: {star['main_name']} | {tier} | V={vm} | {sp} | {bib})\n"
            )

    def _next_alias_impl(self) -> None:
        if self.star_idx >= len(self.stars):
            return
        self.alias_idx += 1
        if self.alias_idx >= len(self.stars[self.star_idx]["manual_aliases"]):
            self.star_idx += 1
            self.alias_idx = 0
            self._search_current(jumped_star=True)
        else:
            self._search_current(jumped_star=(self.alias_idx == 0))

    def _mark_found_impl(self) -> None:
        if self.star_idx >= len(self.stars) or self.alias_idx < 0:
            return
        star = self.stars[self.star_idx]
        alias = star["manual_aliases"][self.alias_idx]
        self.found_hits.append((star, alias))
        self._append_hit(star, alias)
        print(f"  >>> LOGGED HIT: {alias} (saved to {self.hits_path.name})")
        beep(1046, 70)
        beep(1318, 90)
        self.star_idx += 1
        self.alias_idx = 0
        self._search_current(jumped_star=True)

    def _skip_star_impl(self) -> None:
        if self.star_idx >= len(self.stars):
            return
        if self.alias_idx >= 0:
            self.star_idx += 1
        self.alias_idx = 0
        self._search_current(jumped_star=True)

    def stop(self) -> None:
        print("\nExiting Galaxy Map search macro.")
        if self.listener:
            self.listener.stop()

    def run(self) -> None:
        if not self.stars:
            print("No searchable aliases remain after filtering.")
            return

        set_window_title(f"Galaxy Map Macro Ready (0/{len(self.stars)})")
        print("\n--- Galaxy Map Search Macro Active ---")
        print("  F6  -> Hover over the Galaxy Map search box and press F6 to lock it")
        print("  F5  -> (Optional) Hover over a blank UI spot and press F5 for instant unfocus/refocus clearing")
        print("         (If F5 isn't set, the macro clears the box automatically using Backspace)")
        print("  F9  -> Clear previous text and paste next alias")
        print("  F8  -> Found in Elite! Log hit and load next star")
        print("  F7  -> Skip remaining aliases and load next star")
        print("  F10 -> Quit macro\n")

        with keyboard.GlobalHotKeys({
            "<f5>": lambda: self._run_async(self.calibrate_unfocus_pos),
            "<f6>": lambda: self._run_async(self.calibrate_search_box),
            "<f9>": lambda: self._run_async(self._next_alias_impl),
            "<f8>": lambda: self._run_async(self._mark_found_impl),
            "<f7>": lambda: self._run_async(self._skip_star_impl),
            "<f10>": self.stop,
        }) as h:
            self.listener = h
            h.join()

        if self.found_hits:
            print(f"\nLogged {len(self.found_hits)} manual hit(s) to {self.hits_path.name}:")
            for star, alias in self.found_hits:
                print(f"  {alias}  (SIMBAD: {star['main_name']})")


def launch_queue_prompt(base_path: Path, unmatched: list[dict]) -> None:
    if not unmatched:
        return
    if not QUEUE_AVAILABLE:
        print("\nTip: Install 'pyperclip' and 'pynput' to enable the Galaxy Map search macro:")
        print("     python3 -m pip install pyperclip pynput")
        return

    high_n = sum(1 for u in unmatched if u["tier"] == "HIGH")
    med_n = sum(1 for u in unmatched if u["tier"] == "MED")
    low_n = sum(1 for u in unmatched if u["tier"] == "LOW")

    print(f"\nUnmatched tiers available -> HIGH: {high_n} | MED: {med_n} | LOW: {low_n}")
    raw = input(
        "Enter tiers to queue in Galaxy Map (e.g. low, med+low, high, all) [Enter to skip]: "
    ).strip().lower()
    if not raw:
        return

    tokens = [t for t in re.split(r"[\s,+/]+", raw) if t]
    selected: set[str] = set()
    for tok in tokens:
        if tok in {"a", "all"}:
            selected.update({"HIGH", "MED", "LOW"})
        elif tok in {"h", "high"}:
            selected.add("HIGH")
        elif tok in {"m", "med", "medium"}:
            selected.add("MED")
        elif tok in {"l", "low"}:
            selected.add("LOW")

    if not selected:
        print("No valid tiers selected; skipping macro.")
        return

    queued = [u for u in unmatched if u["tier"] in selected]
    if not queued:
        print("There are no unmatched stars in the selected tier(s).")
        return

    queue = GalaxyMapSearchQueue(queued, get_manual_hits_path(base_path))
    if not queue.stars:
        print("No searchable stars remained in the selected tier(s) after skipping ignored prefixes.")
        return

    print(f"Queued {len(queue.stars)} star(s) from {', '.join(sorted(selected))}.")
    queue.run()


def main() -> None:
    if len(sys.argv) < 2:
        print("Usage: python3 spansh_cluster_check.py <simbad_export.csv OR _spansh_matches.txt>")
        sys.exit(1)

    input_path = Path(sys.argv[1]).expanduser().resolve()
    if not input_path.exists():
        print(f"File not found: {input_path}")
        sys.exit(1)

    # Shortcut mode: load unmatched candidates straight from an existing report
    if is_existing_report(input_path):
        unmatched = load_unmatched_from_report(input_path)
        print(f"Loaded {len(unmatched)} unmatched stars directly from {input_path.name} (skipping Spansh).")
        launch_queue_prompt(input_path, unmatched)
        return

    stars = load_simbad_export(input_path)
    print(f"Loaded {len(stars)} unique stars from {input_path.name}. Checking against Spansh...\n")

    session = requests.Session()
    session.headers.update({"User-Agent": "EliteSimbadClusterChecker/1.0"})

    confirmed = []
    unmatched_raw = []
    seen_systems = set()
    cache: dict[str, dict | None] = {}

    progress = SpanshProgressTracker(len(stars), input_path.name)
    progress.start()
    completed_cleanly = False

    try:
        for idx, star in enumerate(stars, start=1):
            match = None
            checked_aliases = []

            for alias in star["aliases"]:
                cleaned = clean_alias_for_elite(alias)
                if not cleaned or is_skipped_alias(cleaned):
                    continue
                checked_aliases.append(cleaned)
                key = cleaned.lower()
                if key in cache:
                    match = cache[key]
                else:
                    match = lookup_spansh(session, cleaned, log_fn=progress.log)
                    cache[key] = match
                    time.sleep(REQUEST_DELAY_SEC)
                if match:
                    break

            if match:
                sys_key = match["spansh_name"].lower()
                if sys_key not in seen_systems:
                    seen_systems.add(sys_key)
                    confirmed.append({**star, **match})
                    msg = f"[{idx}/{len(stars)}] HIT   {star['main_name']} -> {match['spansh_name']}"
                else:
                    msg = f"[{idx}/{len(stars)}] DUP   {star['main_name']} -> {match['spansh_name']} (already logged)"
            else:
                unmatched_raw.append(star)
                checked_str = ", ".join(checked_aliases) if checked_aliases else "none"
                msg = f"[{idx}/{len(stars)}] MISS  {star['main_name']}  (checked: {checked_str})"

            progress.log_and_update(msg, idx, len(confirmed))

        completed_cleanly = True
    finally:
        progress.finish(completed=completed_cleanly)

    unmatched = [assess_unmatched_star(s) for s in unmatched_raw]
    unmatched.sort(
        key=lambda u: (
            u["tier_rank"],
            0 if u["pre_plx"] else 1,
            u["v_mag"] if u["v_mag"] is not None else 99.0,
            -(u["membership"] if u["membership"] is not None else -1.0),
        )
    )

    output_path = write_results(input_path, len(stars), confirmed, unmatched)

    high_candidates = [u for u in unmatched if u["tier"] == "HIGH"]
    med_candidates = [u for u in unmatched if u["tier"] == "MED"]

    print(f"\nFound {len(confirmed)} unique Spansh matches out of {len(stars)} stars.")
    print(
        f"Unmatched manual candidates -> HIGH: {len(high_candidates)} | "
        f"MED: {len(med_candidates)} | LOW: {len(unmatched) - len(high_candidates) - len(med_candidates)}"
    )
    print(f"\nSaved full report to: {output_path.name}")

    launch_queue_prompt(output_path, unmatched)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nStopped by user.")
    except Exception:
        print("\nAn unexpected error occurred:")
        traceback.print_exc()
    finally:
        try:
            input("\nPress Enter to close...")
        except EOFError:
            pass
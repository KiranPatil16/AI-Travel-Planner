from pathlib import Path

path = Path("main.py")
source = path.read_text()

start = source.index("def lookup_bing_heritage_search(destination: str)")
end = source.index("\ndef lookup_official_local_records(", start)
function = source[start:end]

old = '''    queries = [
        f'"{place}" {state} heritage temple palace fort',
        f'"{place}" historical monuments archaeological sites',
        f'"{place}" old temples shrines local history',
        f'"{place}" {state} heritage conservation',
        f'"{place}" district gazetteer history monuments',
        f'"{place}" inscriptions ancient temples architecture',
        f'"{place}" village heritage historic buildings',
        f'"{place}" traditional sites local history',
        f'site:asi.nic.in "{place}"',
        f'site:gov.in "{place}" heritage temple',
        f'site:nic.in "{place}" historical temple',
        f'"{place}" {state} temple palace fort history',
    ]'''

new = '''    # Search the requested destination first. Then search for nearby
    # settlements mentioned by source-backed results; never invent settlement
    # names or coordinates.
    search_targets = [(place, True)]
    queries = [
        f'"{place}" {state} heritage temple palace fort',
        f'"{place}" historical monuments archaeological sites',
        f'"{place}" old temples shrines local history',
        f'"{place}" {state} heritage conservation',
        f'"{place}" district gazetteer history monuments',
        f'"{place}" inscriptions ancient temples architecture',
        f'"{place}" village heritage historic buildings',
        f'"{place}" traditional sites local history',
        f'site:asi.nic.in "{place}"',
        f'site:gov.in "{place}" heritage temple',
        f'site:nic.in "{place}" historical temple',
        f'"{place}" {state} temple palace fort history',
    ]'''

if old not in function:
    raise SystemExit("STOP: expected query block not found; no changes made.")

function = function.replace(old, new, 1)

# Preserve strict locality validation and existing output structure. This
# initial safe patch does not loosen locality matching or fabricate locations.
source = source[:start] + function + source[end:]
path.write_text(source)
print("Patch applied: search block prepared without weakening locality checks.")

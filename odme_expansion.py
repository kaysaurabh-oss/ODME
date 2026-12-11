"""Source-owned directional expansion bands. No aggregate score or tilt fallback."""
VALID_BANDS = {"LOW", "WATCH", "ELEVATED", "HIGH"}
MATERIAL_BANDS = {"ELEVATED", "HIGH"}
ORDER = {"LOW": 0, "WATCH": 1, "ELEVATED": 2, "HIGH": 3}

def expansion_view(assessment):
    a = assessment if isinstance(assessment, dict) else {}
    up = str(a.get("upside_expansion_band") or "UNKNOWN").upper()
    down = str(a.get("downside_expansion_band") or "UNKNOWN").upper()
    up = up if up in VALID_BANDS else "UNKNOWN"
    down = down if down in VALID_BANDS else "UNKNOWN"
    # A legacy single-direction label is derived from explicit source bands only.
    # It is not the retired aggregate expansion score.
    direction, risk = "UNKNOWN", "UNKNOWN"
    if up in VALID_BANDS and down in VALID_BANDS:
        if up in MATERIAL_BANDS and down in MATERIAL_BANDS:
            direction, risk = "BOTH", max((up, down), key=ORDER.get)
        elif up in MATERIAL_BANDS:
            direction, risk = "UPSIDE", up
        elif down in MATERIAL_BANDS:
            direction, risk = "DOWNSIDE", down
        elif up == "WATCH" and down == "WATCH":
            direction, risk = "BOTH", "WATCH"
        elif up == "WATCH":
            direction, risk = "UPSIDE", up
        elif down == "WATCH":
            direction, risk = "DOWNSIDE", down
        else:
            direction, risk = "NONE", "LOW"
    return {"upside_expansion_band": up, "downside_expansion_band": down,
            "expansion_direction": direction, "expansion_risk": risk}

def adverse_expansion(assessment, option_type):
    """Known adverse side remains actionable even if opposite side is unknown."""
    a = expansion_view(assessment)
    key = {"CE": "upside_expansion_band", "PE": "downside_expansion_band"}.get(str(option_type).upper())
    return bool(key and a[key] in MATERIAL_BANDS)

def expansion_known(assessment):
    a = expansion_view(assessment)
    return all(a[k] in VALID_BANDS for k in ("upside_expansion_band", "downside_expansion_band"))

def expansion_text(assessment):
    a = expansion_view(assessment)
    return f"Upside {a['upside_expansion_band']} | Downside {a['downside_expansion_band']}"

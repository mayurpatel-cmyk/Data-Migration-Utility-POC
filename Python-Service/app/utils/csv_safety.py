from typing import Any, Mapping, Sequence


def normalize_spreadsheet_headers(values: Sequence[Any]) -> list[str]:
    headers = []
    used = set()
    for index, value in enumerate(values):
        base = str(value).strip() if value is not None else ""
        if not base:
            base = f"Unnamed_{index}"
        header = base
        suffix = 2
        while header in used:
            header = f"{base}_{suffix}"
            suffix += 1
        used.add(header)
        headers.append(header)
    return headers


def spreadsheet_safe_cell(value: Any) -> Any:
    if not isinstance(value, str):
        return value

    first_non_whitespace = value.lstrip()
    if value.startswith(("\t", "\r", "\n")) or first_non_whitespace.startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def spreadsheet_safe_header(fieldnames: Sequence[str]) -> dict[str, Any]:
    return {field: spreadsheet_safe_cell(field) for field in fieldnames}


def spreadsheet_safe_row(row: Mapping[str, Any]) -> dict[str, Any]:
    return {key: spreadsheet_safe_cell(value) for key, value in row.items()}

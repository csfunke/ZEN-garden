"""Convert a ZEN-garden v3 dataset into the v4 input format."""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import sys
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

ATTRIBUTE_FILENAMES = ("attributes.json", "attributes.yaml", "attributes.yml")
SYSTEM_FILENAMES = ("system.json", "system.yaml", "system.yml")
STORAGE_PATH = Path("set_technologies") / "set_storage_technologies"
POWER_ATTRIBUTE = "capacity_addition_unbounded"
ENERGY_ATTRIBUTE = "capacity_addition_unbounded_energy"
ENERGY_UNIT_ATTRIBUTES = (
    "capacity_addition_min_energy",
    "capacity_addition_max_energy",
    "capacity_limit_energy",
    "capacity_existing_energy",
)
YAML_POWER_KEY = re.compile(
    r"^(?P<indent>[ \t]*)(?P<list>-\s+)?"
    r"(?P<quote>['\"]?)capacity_addition_unbounded(?P=quote)\s*:"
)


class ConversionError(Exception):
    """Indicate that a dataset cannot be converted safely."""


@dataclass(frozen=True)
class AttributeEdit:
    """Describe one storage attribute file that needs migration."""

    relative_path: Path
    default_value: int | float | str
    energy_unit: str
    converted_text: str


@dataclass(frozen=True)
class ConversionPlan:
    """Contain the validated edits for one dataset conversion."""

    edits: tuple[AttributeEdit, ...]
    compatible_count: int
    storage_count: int


def _normalize_mapping_list(value: Any, context: str) -> dict[str, Any]:
    """Normalize a mapping or deprecated list of mappings."""
    if isinstance(value, Mapping):
        normalized_mapping: dict[str, Any] = {}
        for key, item_value in value.items():
            if not isinstance(key, str):
                raise ConversionError(f"{context} contains a non-string key")
            normalized_mapping[key] = item_value
        return normalized_mapping
    if not isinstance(value, list):
        raise ConversionError(f"{context} must be a mapping or list of mappings")

    normalized: dict[str, Any] = {}
    for item in value:
        if not isinstance(item, Mapping):
            raise ConversionError(f"{context} contains a non-mapping list item")
        for key, item_value in item.items():
            if not isinstance(key, str):
                raise ConversionError(f"{context} contains a non-string key")
            if key in normalized:
                raise ConversionError(f"{context} contains duplicate key '{key}'")
            normalized[key] = item_value
    return normalized


def _normalize_attributes(data: Any, path: Path) -> dict[str, dict[str, Any]]:
    """Normalize all supported v3 attribute structures."""
    outer = _normalize_mapping_list(data, str(path))
    normalized: dict[str, dict[str, Any]] = {}
    for name, value in outer.items():
        normalized[name] = _normalize_mapping_list(value, f"{path}: {name}")
    return normalized


def _load_attributes(path: Path) -> tuple[str, Any, dict[str, dict[str, Any]]]:
    """Load and normalize one JSON or YAML attribute file."""
    try:
        text = path.read_text(encoding="utf-8")
        data = json.loads(text) if path.suffix == ".json" else yaml.safe_load(text)
    except (OSError, json.JSONDecodeError, yaml.YAMLError) as exc:
        raise ConversionError(f"Could not parse '{path}': {exc}") from exc
    return text, data, _normalize_attributes(data, path)


def _validate_numeric_default(value: Any, path: Path, attribute: str) -> None:
    """Require a scalar numeric value accepted by the model input format."""
    if isinstance(value, bool) or isinstance(value, (Mapping, list)) or value is None:
        raise ConversionError(
            f"'{path}': {attribute}.default_value must be a numeric scalar"
        )
    try:
        numeric_value = float(value)
    except (TypeError, ValueError) as exc:
        raise ConversionError(
            f"'{path}': {attribute}.default_value must be a numeric scalar"
        ) from exc
    if math.isnan(numeric_value):
        raise ConversionError(f"'{path}': {attribute}.default_value must not be NaN")


def _validate_attribute(
    attributes: Mapping[str, Mapping[str, Any]], name: str, path: Path
) -> None:
    """Validate the fields required by an existing capacity attribute."""
    attribute = attributes[name]
    if "default_value" not in attribute:
        raise ConversionError(f"'{path}': {name} is missing 'default_value'")
    _validate_numeric_default(attribute["default_value"], path, name)
    unit = attribute.get("unit")
    if not isinstance(unit, str) or not unit.strip():
        raise ConversionError(f"'{path}': {name} is missing a valid 'unit'")


def _find_energy_unit(attributes: Mapping[str, Mapping[str, Any]], path: Path) -> str:
    """Return the first valid energy-capacity unit in the defined priority order."""
    for name in ENERGY_UNIT_ATTRIBUTES:
        attribute = attributes.get(name)
        if attribute is None:
            continue
        unit = attribute.get("unit")
        if isinstance(unit, str) and unit.strip():
            return unit
    candidates = ", ".join(ENERGY_UNIT_ATTRIBUTES)
    raise ConversionError(
        f"'{path}': cannot infer an energy unit; expected a valid unit in one of "
        f"{candidates}"
    )


def _reject_symlinks(source: Path) -> None:
    """Reject source trees whose copy could escape through a symbolic link."""
    if source.is_symlink():
        raise ConversionError(f"Source dataset '{source}' is a symbolic link")
    for root, directories, files in os.walk(source, followlinks=False):
        root_path = Path(root)
        for name in [*directories, *files]:
            path = root_path / name
            if path.is_symlink():
                raise ConversionError(f"Symbolic links are not supported: '{path}'")


def _validate_paths(source: Path, destination: Path) -> tuple[Path, Path]:
    """Validate and resolve the source and destination paths."""
    if not source.exists() or not source.is_dir():
        raise ConversionError(f"Source dataset is not a directory: '{source}'")
    _reject_symlinks(source)
    source = source.resolve()
    destination = destination.resolve()
    if destination.exists():
        raise ConversionError(f"Destination already exists: '{destination}'")
    if not destination.parent.exists() or not destination.parent.is_dir():
        raise ConversionError(
            f"Destination parent is not a directory: '{destination.parent}'"
        )
    if destination == source or source in destination.parents:
        raise ConversionError(
            f"Destination must not be the source or inside it: '{destination}'"
        )
    return source, destination


def build_conversion_plan(source: Path) -> ConversionPlan:
    """Validate a source dataset and return all required attribute edits.

    Args:
        source: Resolved path to the v3 dataset root.

    Returns:
        A complete, validated conversion plan.

    Raises:
        ConversionError: If the dataset is ambiguous or cannot be migrated.
    """
    system_files = [
        source / name for name in SYSTEM_FILENAMES if (source / name).is_file()
    ]
    if len(system_files) != 1:
        names = ", ".join(SYSTEM_FILENAMES)
        raise ConversionError(
            f"Dataset '{source}' must contain exactly one system file ({names}); "
            f"found {len(system_files)}"
        )

    storage_root = source / STORAGE_PATH
    if not storage_root.exists():
        return ConversionPlan(edits=(), compatible_count=0, storage_count=0)
    if not storage_root.is_dir():
        raise ConversionError(
            f"Storage technology path is not a directory: '{storage_root}'"
        )

    edits: list[AttributeEdit] = []
    compatible_count = 0
    storage_directories = sorted(
        path for path in storage_root.iterdir() if path.is_dir()
    )
    for technology_path in storage_directories:
        attribute_files = [
            technology_path / name
            for name in ATTRIBUTE_FILENAMES
            if (technology_path / name).is_file()
        ]
        if len(attribute_files) != 1:
            names = ", ".join(ATTRIBUTE_FILENAMES)
            raise ConversionError(
                f"Storage technology '{technology_path}' must contain exactly one "
                f"attribute file ({names}); found {len(attribute_files)}"
            )
        attribute_path = attribute_files[0]
        text, data, attributes = _load_attributes(attribute_path)
        if ENERGY_ATTRIBUTE in attributes:
            _validate_attribute(attributes, ENERGY_ATTRIBUTE, attribute_path)
            compatible_count += 1
            continue
        if POWER_ATTRIBUTE not in attributes:
            raise ConversionError(
                f"'{attribute_path}' is missing required '{POWER_ATTRIBUTE}'"
            )
        _validate_attribute(attributes, POWER_ATTRIBUTE, attribute_path)
        energy_unit = _find_energy_unit(attributes, attribute_path)
        default_value = attributes[POWER_ATTRIBUTE]["default_value"]
        if attribute_path.suffix == ".json":
            updated = _insert_json_attribute(
                data, default_value, energy_unit, attribute_path
            )
            converted_text = f"{json.dumps(updated, indent=2)}\n"
        else:
            converted_text = _insert_yaml_attribute(
                text, default_value, energy_unit, attribute_path
            )
        edits.append(
            AttributeEdit(
                relative_path=attribute_path.relative_to(source),
                default_value=default_value,
                energy_unit=energy_unit,
                converted_text=converted_text,
            )
        )
    return ConversionPlan(
        edits=tuple(edits),
        compatible_count=compatible_count,
        storage_count=len(storage_directories),
    )


def _insert_json_attribute(
    data: Any,
    default_value: int | float | str,
    energy_unit: str,
    path: Path,
) -> Any:
    """Insert the energy attribute after its power counterpart in JSON data."""
    new_value = {"default_value": default_value, "unit": energy_unit}
    if isinstance(data, Mapping):
        updated: dict[str, Any] = {}
        inserted = False
        for key, value in data.items():
            updated[key] = value
            if key == POWER_ATTRIBUTE:
                updated[ENERGY_ATTRIBUTE] = new_value
                inserted = True
        if inserted:
            return updated
    elif isinstance(data, list):
        updated_list: list[Any] = []
        inserted = False
        for item in data:
            updated_list.append(item)
            if isinstance(item, Mapping) and POWER_ATTRIBUTE in item:
                updated_list.append({ENERGY_ATTRIBUTE: new_value})
                inserted = True
        if inserted:
            return updated_list
    raise ConversionError(f"Could not locate '{POWER_ATTRIBUTE}' in '{path}'")


def _yaml_insertion_index(lines: list[str], source_index: int, base_indent: int) -> int:
    """Find the end of a YAML top-level attribute while retaining its comments."""
    pending_trivia: int | None = None
    for index in range(source_index + 1, len(lines)):
        stripped = lines[index].lstrip(" \t")
        if not stripped.strip() or stripped.startswith("#"):
            if pending_trivia is None:
                pending_trivia = index
            continue
        indentation = len(lines[index]) - len(stripped)
        if indentation <= base_indent:
            return pending_trivia if pending_trivia is not None else index
        pending_trivia = None
    return pending_trivia if pending_trivia is not None else len(lines)


def _insert_yaml_attribute(
    text: str,
    default_value: int | float | str,
    energy_unit: str,
    path: Path,
) -> str:
    """Insert one attribute block without reserializing the YAML document."""
    lines = text.splitlines(keepends=True)
    matches: list[tuple[int, re.Match[str]]] = []
    for index, line in enumerate(lines):
        match = YAML_POWER_KEY.match(line)
        if match is not None:
            matches.append((index, match))
    if len(matches) != 1:
        raise ConversionError(
            f"Expected one top-level '{POWER_ATTRIBUTE}' key in '{path}'; "
            f"found {len(matches)}"
        )

    source_index, match = matches[0]
    indent = match.group("indent")
    list_prefix = match.group("list")
    insertion_index = _yaml_insertion_index(lines, source_index, len(indent))
    newline = "\r\n" if "\r\n" in text else "\n"
    prefix = f"{indent}- " if list_prefix else indent
    child_indent = f"{indent}{'    ' if list_prefix else '  '}"
    rendered_value = _render_yaml_scalar(default_value)
    rendered_unit = _render_yaml_scalar(energy_unit)
    block = (
        f"{prefix}{ENERGY_ATTRIBUTE}:{newline}"
        f"{child_indent}default_value: {rendered_value}{newline}"
        f"{child_indent}unit: {rendered_unit}{newline}"
    )
    if insertion_index == len(lines) and lines and not lines[-1].endswith(("\n", "\r")):
        block = newline + block
    lines.insert(insertion_index, block)
    return "".join(lines)


def _render_yaml_scalar(value: int | float | str) -> str:
    """Render one scalar without PyYAML's document-end marker."""
    return yaml.safe_dump(value, default_flow_style=True, sort_keys=False).splitlines()[
        0
    ]


def _apply_edit(dataset: Path, edit: AttributeEdit) -> None:
    """Apply one prevalidated edit to the staged dataset."""
    path = dataset / edit.relative_path
    path.write_text(edit.converted_text, encoding="utf-8")


def convert_dataset(source: Path, destination: Path) -> ConversionPlan:
    """Copy and convert one v3 dataset atomically.

    Args:
        source: Path to the source v3 dataset.
        destination: New path for the converted v4 dataset.

    Returns:
        The conversion plan that was applied.

    Raises:
        ConversionError: If validation, copying, or conversion fails.
    """
    source, destination = _validate_paths(source, destination)
    plan = build_conversion_plan(source)
    staging_root: Path | None = None
    try:
        staging_root = Path(
            tempfile.mkdtemp(
                prefix=f".{destination.name}.conversion-", dir=destination.parent
            )
        )
        staged_dataset = staging_root / "dataset"
        shutil.copytree(source, staged_dataset)
        for edit in plan.edits:
            _apply_edit(staged_dataset, edit)
        staged_dataset.rename(destination)
    except ConversionError:
        raise
    except OSError as exc:
        raise ConversionError(f"Could not create converted dataset: {exc}") from exc
    finally:
        if staging_root is not None and staging_root.exists():
            shutil.rmtree(staging_root)
    return plan


def _build_parser() -> argparse.ArgumentParser:
    """Create the command-line argument parser."""
    parser = argparse.ArgumentParser(
        description="Copy and convert one ZEN-garden v3 dataset to v4."
    )
    parser.add_argument("source", type=Path, help="v3 dataset directory")
    parser.add_argument("destination", type=Path, help="new v4 dataset directory")
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run the v3-to-v4 converter command-line interface."""
    args = _build_parser().parse_args(argv)
    try:
        plan = convert_dataset(args.source, args.destination)
    except ConversionError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    print(
        f"Converted {len(plan.edits)} storage technology(s); "
        f"already compatible: {plan.compatible_count}."
    )
    if plan.storage_count == 0:
        print("No storage technologies found; copied dataset unchanged.")
    print(f"Created v4 dataset at '{args.destination.resolve()}'.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
